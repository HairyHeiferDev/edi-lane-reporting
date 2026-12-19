"""Simulated EDI X12 214 (Transportation Carrier Shipment Status Message) feed.

This is a deliberately small, documented profile of the real standard, not a
full X12 implementation. A message is one interchange:

    ISA*00*          *00*          *ZZ*CARRIER        *ZZ*ELR            *261219*0815*^*00401*000000101*0*P*:~
    GS*QM*CARRIER*ELR*20261219*0815*101*X*004010~
    ST*214*0001~
    B10*CLK-48201*PRO-99120*CLKX~
    LX*1~
    AT7*AF*NS*20261219*0815*LT~
    MS1*Toronto*ON*CA~
    SE*6*0001~
    GE*1*101~
    IEA*1*000000101~

Profile rules (enforced here, all of them):

- Envelope: ISA, then one or more GS groups (GS01 must be QM, the 214
  functional id), each with one or more ST*214 transactions, closed by
  SE/GE/IEA trailers whose control numbers and counts must match.
- B10 is required once per transaction. B1001 is our shipment reference
  (CLK-12345), B1002 the carrier's shipment id (optional), B1003 the carrier
  SCAC (optional, 2-4 letters/digits).
- One or more status details per transaction: LX (optional sequence) then
  AT7, optionally followed by MS1 (city, province/state, country).
  AT701 is the status code (see STATUS_CODES), AT702 an optional reason
  code, AT703 the event date CCYYMMDD, AT704 the event time HHMM
  (optional, defaults to 0000), AT705 an optional time code.
- Only the segments in KNOWN_SEGMENTS may appear; anything else is rejected
  rather than silently ignored, so a sender using a different profile finds
  out immediately.
- N1/N3/N4 party segments and L11 reference segments are accepted and
  ignored (they carry no status), so realistic carrier files still parse.

Parsing never touches the database. It returns the status events it found
plus a list of human-readable errors; the caller decides what to apply,
what counts as a duplicate, and what goes to the review queue.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime

# AT701 status code -> (label, status it moves the shipment to or None to
# leave the status unchanged, which current statuses may receive it).
# Codes and meanings follow the X12 214 AT7 code list; only the subset a
# dispatcher desk acts on is in the profile. Anything else is rejected.
IN_FLIGHT = ("In transit", "At terminal", "At rail ramp")
STATUS_CODES = {
    "X3": ("Arrived at pickup location", None, ("Booked",)),
    "CP": ("Completed loading at pickup location", "In transit", ("Booked",)),
    "AF": ("Carrier departed pickup location with shipment", "In transit", ("Booked",)),
    "P1": ("Departed terminal location", "In transit", IN_FLIGHT),
    "X4": ("Arrived at terminal location", "At terminal", IN_FLIGHT),
    "AO": ("Loaded on rail", "At rail ramp", IN_FLIGHT),
    "RL": ("Rail departure from origin intermodal ramp", "In transit", IN_FLIGHT),
    "AR": ("Rail arrival at destination intermodal ramp", "At rail ramp", IN_FLIGHT),
    "X6": ("En route to delivery location", "In transit", IN_FLIGHT),
    "X1": ("Arrived at delivery location", None, IN_FLIGHT),
    "X5": ("Arrived at delivery location loading dock", None, IN_FLIGHT),
    "AH": ("Attempted delivery", None, IN_FLIGHT),
    "BS": ("Refused by consignee", None, IN_FLIGHT),
    "D1": ("Completed unloading at delivery location (delivered)", "Delivered", IN_FLIGHT),
    "CA": ("Shipment cancelled", "Cancelled", ("Booked",)),
    "SD": ("Shipment delayed", None, ("Booked",) + IN_FLIGHT),
    "DA": ("Shipment damaged", None, ("Booked",) + IN_FLIGHT),
    "H1": ("Held", None, ("Booked",) + IN_FLIGHT),
    "AG": ("Estimated delivery date", None, ("Booked",) + IN_FLIGHT),   # updates the ETA
    "E1": ("Estimated time of arrival", None, ("Booked",) + IN_FLIGHT),  # updates the ETA
}
ETA_CODES = ("AG", "E1")          # AT703 carries the new ETA date, not an event date
KNOWN_SEGMENTS = {"ISA", "GS", "ST", "B10", "LX", "AT7", "MS1", "MS2",
                  "N1", "N3", "N4", "L11", "SE", "GE", "IEA"}
TIME_CODES = {"LT", "ET", "CT", "MT", "PT", "UT", "GM", "AD", "AS", "AT", "CD", "CS", "MD", "MS", "PD", "PS"}
REF_RE = re.compile(r"CLK-[0-9]{5}")
SCAC_RE = re.compile(r"[A-Z0-9]{2,4}")
DATE8_RE = re.compile(r"[0-9]{8}")
TIME4_RE = re.compile(r"[0-9]{4}")


@dataclass
class Event:
    """One AT7 status detail, ready to be checked against a shipment."""
    ref: str
    code: str
    label: str
    reason: str
    event_at: datetime          # naive local time as sent; feeds carry no offset
    time_code: str
    city: str = ""
    region: str = ""
    carrier_id: str = ""        # B1002
    scac: str = ""              # B1003


@dataclass
class Transaction:
    st_control: str
    ref: str = ""
    events: list = field(default_factory=list)
    errors: list = field(default_factory=list)


@dataclass
class Interchange:
    sender: str = ""
    receiver: str = ""
    isa_control: str = ""
    gs_control: str = ""
    sent_at: str = ""        # GS04+GS05 of the first group, ISO format
    transactions: list = field(default_factory=list)
    errors: list = field(default_factory=list)   # envelope-level: nothing may be applied


def split_segments(text: str) -> list[list[str]]:
    """Split on the segment terminator ~ and element separator *.
    Newlines between segments (the way humans paste EDI) are tolerated."""
    segments = []
    for chunk in text.split("~"):
        chunk = chunk.strip(" \t\r\n")
        if chunk:
            segments.append([el.strip() for el in chunk.split("*")])
    return segments


def _el(seg: list[str], i: int) -> str:
    return seg[i] if i < len(seg) else ""


def _check_date8(value: str, what: str, errors: list) -> datetime | None:
    if not DATE8_RE.fullmatch(value):
        errors.append(f"{what} must be a CCYYMMDD date, got {value!r}.")
        return None
    try:
        return datetime.strptime(value, "%Y%m%d")
    except ValueError:
        errors.append(f"{what} is not a real calendar date: {value!r}.")
        return None


def _parse_transaction(segs: list[list[str]], st_control: str) -> Transaction:
    txn = Transaction(st_control=st_control)
    err = txn.errors
    b10 = [s for s in segs if s[0] == "B10"]
    if len(b10) != 1:
        err.append(f"Transaction {st_control} must contain exactly one B10 segment, found {len(b10)}.")
        return txn
    ref, carrier_id, scac = _el(b10[0], 1), _el(b10[0], 2), _el(b10[0], 3).upper()
    txn.ref = ref if REF_RE.fullmatch(ref) else ""
    if not REF_RE.fullmatch(ref):
        err.append(f"B1001 shipment reference must look like CLK-12345, got {ref!r}.")
    if scac and not SCAC_RE.fullmatch(scac):
        err.append(f"B1003 carrier SCAC must be 2 to 4 letters or digits, got {scac!r}.")
    if len(carrier_id) > 30:
        err.append("B1002 carrier shipment id is longer than 30 characters.")
    if any(ord(ch) < 32 for ch in carrier_id):
        err.append("B1002 carrier shipment id contains control characters.")

    pending: Event | None = None    # last AT7, so a following MS1 can attach to it
    for seg in segs:
        name = seg[0]
        if name in ("ISA", "GS", "ST", "SE", "GE", "IEA"):
            err.append(f"Envelope segment {name} inside a transaction is not allowed.")
        elif name not in KNOWN_SEGMENTS:
            err.append(f"Segment {name!r} is not part of this 214 profile.")
        elif name == "LX":
            if not _el(seg, 1).isdigit():
                err.append(f"LX01 sequence number must be numeric, got {_el(seg, 1)!r}.")
            pending = None
        elif name == "AT7":
            code = _el(seg, 1).upper()
            reason, day, clock, tcode = _el(seg, 2).upper(), _el(seg, 3), _el(seg, 4) or "0000", _el(seg, 5).upper()
            when = _check_date8(day, "AT703 event date", err)
            if not TIME4_RE.fullmatch(clock) or int(clock[:2]) > 23 or int(clock[2:]) > 59:
                err.append(f"AT704 event time must be HHMM (24 hour), got {clock!r}.")
                when = None
            if tcode and tcode not in TIME_CODES:
                err.append(f"AT705 time code {tcode!r} is not a known X12 time code.")
            if code not in STATUS_CODES:
                err.append(f"AT701 status code {code!r} is not in this 214 profile "
                           f"(known: {', '.join(sorted(STATUS_CODES))}).")
                pending = None
            elif when is not None:
                when = when.replace(hour=int(clock[:2]), minute=int(clock[2:]))
                pending = Event(ref=ref, code=code, label=STATUS_CODES[code][0], reason=reason,
                                event_at=when, time_code=tcode, carrier_id=carrier_id, scac=scac)
                txn.events.append(pending)
            else:
                pending = None
        elif name == "MS1" and pending is not None:
            city, region = _el(seg, 1), _el(seg, 2)
            if len(city) > 60 or len(region) > 30 or any(ord(ch) < 32 for ch in city + region):
                err.append("MS1 location is too long or contains control characters.")
            pending.city, pending.region = city[:60], region[:30]
    if not any(s[0] == "AT7" for s in segs):
        err.append(f"Transaction {st_control} contains no AT7 status detail.")
    if err:
        txn.events = []      # a transaction with any error applies nothing
    return txn


def parse(text: str) -> Interchange:
    """Parse and validate one interchange. Envelope errors reject everything;
    transaction errors reject only that transaction."""
    out = Interchange()
    err = out.errors
    segs = split_segments(text)
    if not segs:
        err.append("Empty message: no EDI segments found.")
        return out
    names = [s[0] for s in segs]

    isa = segs[0]
    if isa[0] != "ISA":
        err.append(f"Interchange must start with an ISA segment, got {isa[0]!r}.")
        return out
    if len(isa) < 14:
        err.append("ISA segment is too short: sender, receiver and control number are required.")
        return out
    out.sender, out.receiver, out.isa_control = _el(isa, 6), _el(isa, 8), _el(isa, 13)
    if not out.sender.strip() or not out.receiver.strip():
        err.append("ISA06 sender and ISA08 receiver must not be blank.")
    if len(out.sender) > 15 or len(out.receiver) > 15:
        err.append("ISA06 sender and ISA08 receiver are at most 15 characters in X12.")
    if any(ord(ch) < 32 for ch in out.sender + out.receiver):
        err.append("ISA sender/receiver contains control characters.")
    if not out.isa_control.isdigit() or len(out.isa_control) > 9:
        err.append(f"ISA13 interchange control number must be up to 9 digits, got {out.isa_control!r}.")

    iea = segs[-1]
    if iea[0] != "IEA":
        err.append("Interchange must end with an IEA trailer.")
    elif _el(iea, 2) != out.isa_control:
        err.append(f"IEA02 control number {_el(iea, 2)!r} does not match ISA13 {out.isa_control!r}.")
    groups = names.count("GS")
    if iea[0] == "IEA" and not (_el(iea, 1).isdigit() and int(_el(iea, 1)) == groups):
        err.append(f"IEA01 says {_el(iea, 1)!r} functional group(s) but the interchange contains {groups}.")

    # Walk the groups and transactions in order, checking the trailers.
    i, group_count = 1, 0
    while i < len(segs) - 1:
        seg = segs[i]
        if seg[0] != "GS":
            err.append(f"Expected a GS group header, found {seg[0]!r}.")
            break
        group_count += 1
        if _el(seg, 1) != "QM":
            err.append(f"GS01 functional id must be QM for a 214, got {_el(seg, 1)!r}.")
        gs_control = _el(seg, 6)
        if not gs_control.isdigit():
            err.append(f"GS06 group control number must be numeric, got {gs_control!r}.")
        if not out.gs_control:
            out.gs_control = gs_control
        gs_day = _check_date8(_el(seg, 4), "GS04 group date", err)
        if gs_day is not None and not out.sent_at:
            gs_clock = _el(seg, 5) or "0000"
            if TIME4_RE.fullmatch(gs_clock) and int(gs_clock[:2]) <= 23 and int(gs_clock[2:]) <= 59:
                out.sent_at = gs_day.replace(hour=int(gs_clock[:2]),
                                             minute=int(gs_clock[2:])).isoformat()
            else:
                err.append(f"GS05 group time must be HHMM (24 hour), got {gs_clock!r}.")
        i += 1
        txn_count = 0
        while i < len(segs) - 1 and segs[i][0] == "ST":
            st = segs[i]
            if _el(st, 1) != "214":
                err.append(f"ST01 transaction set must be 214, got {_el(st, 1)!r}.")
            st_control = _el(st, 2)
            start = i
            i += 1
            while i < len(segs) and segs[i][0] != "SE":
                i += 1
            if i >= len(segs):
                err.append(f"Transaction {st_control} has no SE trailer.")
                break
            se = segs[i]
            if _el(se, 2) != st_control:
                err.append(f"SE02 control number {_el(se, 2)!r} does not match ST02 {st_control!r}.")
            count = i - start + 1
            if not (_el(se, 1).isdigit() and int(_el(se, 1)) == count):
                err.append(f"SE01 says {_el(se, 1)!r} segments but transaction {st_control} contains {count}.")
            out.transactions.append(_parse_transaction(segs[start + 1:i], st_control))
            txn_count += 1
            i += 1
        if txn_count == 0:
            err.append("GS group contains no ST*214 transaction.")
        if i >= len(segs) - 1 or segs[i][0] != "GE":
            err.append("GS group must end with a GE trailer.")
            break
        ge = segs[i]
        if _el(ge, 2) != gs_control:
            err.append(f"GE02 control number {_el(ge, 2)!r} does not match GS06 {gs_control!r}.")
        if not (_el(ge, 1).isdigit() and int(_el(ge, 1)) == txn_count):
            err.append(f"GE01 says {_el(ge, 1)!r} transaction(s) but the group contains {txn_count}.")
        i += 1
    if group_count == 0 and not err:
        err.append("Interchange contains no GS functional group.")
    return out


def transition_error(code: str, current_status: str) -> str | None:
    """None if this status code may be applied to a shipment in this status."""
    _label, _target, allowed = STATUS_CODES[code]
    if current_status in allowed:
        return None
    if current_status in ("Delivered", "Cancelled"):
        return f"Shipment is already {current_status.lower()}; a {code} status cannot be applied."
    return (f"A {code} status ({STATUS_CODES[code][0].lower()}) cannot be applied "
            f"while the shipment is {current_status.lower()}.")
