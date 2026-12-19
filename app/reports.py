"""Lane performance reporting: CSV import with row-level validation, then
SQL reports (on-time rate by lane, customer, week and service, a weekly
trend, and a drill-down to the shipments behind a number).

The reporting population is its own table (lane_shipments), separate from
the tracked shipments EDI statuses apply to: history is mostly delivered
loads, and importing last quarter's deliveries must not flood that registry. A shipment
is on time when delivered_date <= promised_date. Period filters apply to
the delivery date, which is how a Monday-morning report is normally read.
"""
import csv
import io
import random
import re
import sqlite3
import unicodedata
from datetime import date, timedelta

SERVICES = ("LTL", "Truckload", "Intermodal")
STATUSES = ("Booked", "In transit", "Delivered", "Cancelled")
REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{2,29}")
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
MAX_PLACE = 60
MAX_ROWS = 5000            # one import file; the 1 MB body limit binds first in practice
MAX_ERRORS_SHOWN = 100

COLUMNS = ("reference", "customer", "origin", "destination", "service",
           "pickup_date", "promised_date", "delivered_date", "status", "pod_received")
ALIASES = {"ref": "reference", "shipment": "reference", "lane_origin": "origin",
           "lane_destination": "destination", "pickup": "pickup_date",
           "promised": "promised_date", "eta": "promised_date",
           "delivered": "delivered_date", "pod": "pod_received"}

# group_by value -> (SQL expression for the group key, label for the UI)
GROUPS = {
    "lane": ("origin || ' to ' || destination", "Lane"),
    "customer": ("customer", "Customer"),
    "service": ("service", "Service"),
    # Monday of the delivery week, so the label sorts and reads as a week.
    "week": ("date(delivered, 'weekday 0', '-6 days')", "Week of (Monday)"),
}


def _date(text: str) -> date | None:
    text = (text or "").strip()
    if not DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _place(value: str, what: str, errors: list) -> str:
    value = (value or "").strip()
    if not value:
        errors.append(f"{what} is required.")
    elif len(value) > MAX_PLACE:
        errors.append(f"{what} is longer than {MAX_PLACE} characters.")
    elif any(unicodedata.category(ch).startswith("C") for ch in value):
        errors.append(f"{what} contains control characters.")
    return value


def validate_row(row: dict, today: date) -> tuple[dict | None, list]:
    """One CSV row -> (record, errors). The record is None when errors exist,
    so a bad row is reported and skipped, never half-imported."""
    errors: list[str] = []
    ref = (row.get("reference") or "").strip()
    if not REF_RE.fullmatch(ref):
        errors.append("reference must be 3 to 30 letters, numbers or dashes.")
    customer = _place(row.get("customer", ""), "customer", errors)
    origin = _place(row.get("origin", ""), "origin", errors)
    destination = _place(row.get("destination", ""), "destination", errors)
    if origin and destination and origin.lower() == destination.lower():
        errors.append("destination must differ from origin.")
    service = next((s for s in SERVICES if s.lower() == (row.get("service") or "").strip().lower()), None)
    if service is None:
        errors.append("service must be LTL, Truckload or Intermodal.")
    status = next((s for s in STATUSES if s.lower() == (row.get("status") or "").strip().lower()), None)
    if status is None:
        errors.append("status must be Booked, In transit, Delivered or Cancelled.")
    pickup = _date(row.get("pickup_date", ""))
    if pickup is None:
        errors.append("pickup_date must be a YYYY-MM-DD date.")
    promised = _date(row.get("promised_date", ""))
    if promised is None:
        errors.append("promised_date must be a YYYY-MM-DD date.")
    if pickup and promised and promised < pickup:
        errors.append("promised_date is before pickup_date.")
    delivered_text = (row.get("delivered_date") or "").strip()
    delivered = _date(delivered_text) if delivered_text else None
    if delivered_text and delivered is None:
        errors.append("delivered_date must be a YYYY-MM-DD date.")
    if status == "Delivered" and not delivered_text:
        errors.append("delivered_date is required when status is Delivered.")
    if status and status != "Delivered" and delivered_text:
        errors.append("delivered_date must be blank unless status is Delivered.")
    if pickup and delivered and delivered < pickup:
        errors.append("delivered_date is before pickup_date.")
    if delivered and delivered > today:
        errors.append("delivered_date is in the future.")
    pod_text = (row.get("pod_received") or "").strip().lower()
    if pod_text in ("yes", "y", "true", "1"):
        pod = 1
    elif pod_text in ("no", "n", "false", "0", ""):
        pod = 0
    else:
        pod, _ = 0, errors.append("pod_received must be yes or no.")
    if pod and status != "Delivered":
        errors.append("pod_received can only be yes for a delivered shipment.")
    if errors:
        return None, errors
    return {"ref": ref, "customer": customer, "origin": origin, "destination": destination,
            "service": service, "pickup": pickup.isoformat(), "promised": promised.isoformat(),
            "delivered": delivered.isoformat() if delivered else None,
            "status": status, "pod": pod}, []


def import_csv(conn: sqlite3.Connection, text: str, actor: str, today: date) -> dict:
    """Import valid rows, report invalid ones by line number. Raises ValueError
    only when the file itself is unusable (no header, missing columns)."""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("The file is empty. Expected a header row: " + ",".join(COLUMNS))
    header = {}
    for name in reader.fieldnames:
        key = (name or "").strip().lower().replace(" ", "_")
        header[name] = ALIASES.get(key, key)
    if len(set(header.values())) != len(header):
        raise ValueError("The header contains duplicate columns.")
    missing = [c for c in COLUMNS if c not in header.values()]
    if missing:
        raise ValueError("Missing column(s): " + ", ".join(missing) +
                         ". Expected header: " + ",".join(COLUMNS))
    existing = {r[0].upper() for r in conn.execute("SELECT ref FROM lane_shipments")}
    seen, records, row_errors = set(), [], []
    total = 0
    for raw in reader:
        line = reader.line_num          # physical line, even after quoted newlines
        if raw is None or all(not (v or "").strip() for v in raw.values() if v is not None):
            continue                      # blank lines are not errors
        total += 1
        if total > MAX_ROWS:
            raise ValueError(f"Import is limited to {MAX_ROWS} rows per file.")
        row = {header[k]: v for k, v in raw.items() if k in header}
        record, errors = validate_row(row, today)
        if raw.get(None):               # more fields than the header has columns
            errors.append("row has more fields than the header.")
        ref = (row.get("reference") or "").strip()
        if ref and ref.upper() in seen:
            errors.append(f"reference {ref} appears more than once in this file.")
        elif ref and ref.upper() in existing:
            errors.append(f"reference {ref} was already imported.")
        seen.add(ref.upper())
        if errors:
            row_errors.append({"line": line, "reference": ref or None, "errors": errors})
        else:
            records.append(record)
    cur = conn.execute(
        "INSERT INTO import_batches(at, actor, rows_total, imported, rejected) VALUES (?,?,?,?,?)",
        (today.isoformat(), actor, total, len(records), len(row_errors)))
    conn.executemany(
        "INSERT INTO lane_shipments(ref,customer,origin,destination,service,pickup,promised,"
        "delivered,status,pod,source,batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [(r["ref"], r["customer"], r["origin"], r["destination"], r["service"], r["pickup"],
          r["promised"], r["delivered"], r["status"], r["pod"], "import", cur.lastrowid)
         for r in records])
    return {"batch_id": cur.lastrowid, "rows_total": total, "imported": len(records),
            "rejected": len(row_errors), "errors": row_errors[:MAX_ERRORS_SHOWN],
            "errors_truncated": len(row_errors) > MAX_ERRORS_SHOWN}


def _where(filters: dict) -> tuple[str, list]:
    """Delivered shipments in the period, plus optional exact-match filters.
    Column names come only from this whitelist; values are parameters."""
    clauses, params = ["status = 'Delivered'", "delivered IS NOT NULL"], []
    if filters.get("date_from"):
        clauses.append("delivered >= ?")
        params.append(filters["date_from"])
    if filters.get("date_to"):
        clauses.append("delivered <= ?")
        params.append(filters["date_to"])
    for key in ("customer", "origin", "destination", "service"):
        if filters.get(key):
            clauses.append(f"{key} = ?")
            params.append(filters[key])
    return " AND ".join(clauses), params


_METRICS = """
    COUNT(*) AS delivered,
    SUM(CASE WHEN delivered <= promised THEN 1 ELSE 0 END) AS on_time,
    SUM(CASE WHEN delivered > promised THEN 1 ELSE 0 END) AS late,
    AVG(julianday(delivered) - julianday(pickup)) AS avg_transit_days,
    AVG(CASE WHEN delivered > promised
             THEN julianday(delivered) - julianday(promised) END) AS avg_days_late,
    SUM(pod) AS pod_received
"""


def _shape(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("delivered", "on_time", "late", "pod_received"):
        d[k] = d[k] or 0                # SUM over no rows is NULL, not zero
    delivered = d["delivered"]
    d["on_time_rate"] = round(100.0 * d["on_time"] / delivered, 1) if delivered else None
    d["pod_rate"] = round(100.0 * d["pod_received"] / delivered, 1) if delivered else None
    for k in ("avg_transit_days", "avg_days_late"):
        d[k] = round(d[k], 2) if d[k] is not None else None
    return d


def report(conn: sqlite3.Connection, group_by: str, filters: dict) -> dict:
    expr, label = GROUPS[group_by]
    where, params = _where(filters)
    order = "group_key" if group_by == "week" else "delivered DESC, group_key"
    rows = conn.execute(
        f"SELECT {expr} AS group_key, {_METRICS} FROM lane_shipments WHERE {where} "
        f"GROUP BY group_key ORDER BY {order}", params).fetchall()
    total = conn.execute(
        f"SELECT {_METRICS} FROM lane_shipments WHERE {where}", params).fetchone()
    # Cancelled loads have no delivery date, so the period applies to pickup;
    # every other filter applies exactly as it does to the delivered rows.
    c_clauses, c_params = ["status = 'Cancelled'"], []
    if filters.get("date_from"):
        c_clauses.append("pickup >= ?"); c_params.append(filters["date_from"])
    if filters.get("date_to"):
        c_clauses.append("pickup <= ?"); c_params.append(filters["date_to"])
    for key in ("customer", "origin", "destination", "service"):
        if filters.get(key):
            c_clauses.append(f"{key} = ?"); c_params.append(filters[key])
    cancelled = conn.execute(
        f"SELECT COUNT(*) FROM lane_shipments WHERE {' AND '.join(c_clauses)}",
        c_params).fetchone()[0]
    return {"group_by": group_by, "group_label": label, "filters": filters,
            "summary": {**_shape(total), "cancelled": cancelled},
            "rows": [_shape(r) for r in rows]}


def trend(conn: sqlite3.Connection, filters: dict) -> list:
    """Weekly on-time series for the same population, oldest first."""
    expr, _ = GROUPS["week"]
    where, params = _where(filters)
    rows = conn.execute(
        f"SELECT {expr} AS week_of, {_METRICS} FROM lane_shipments WHERE {where} "
        f"GROUP BY week_of ORDER BY week_of", params).fetchall()
    return [_shape(r) for r in rows]


def drilldown(conn: sqlite3.Connection, group_by: str, key: str, filters: dict,
              limit: int = 200) -> tuple[list, int]:
    """The delivered shipments behind one report row, plus the true total
    so a capped list is never presented as the whole group."""
    expr, _ = GROUPS[group_by]
    where, params = _where(filters)
    total = conn.execute(
        f"SELECT COUNT(*) FROM lane_shipments WHERE {where} AND ({expr}) = ?",
        [*params, key]).fetchone()[0]
    rows = conn.execute(
        f"SELECT ref, customer, origin, destination, service, pickup, promised, delivered, pod, "
        f"CASE WHEN delivered <= promised THEN 1 ELSE 0 END AS on_time, "
        f"CAST(julianday(delivered) - julianday(promised) AS INTEGER) AS days_vs_promise "
        f"FROM lane_shipments WHERE {where} AND ({expr}) = ? "
        f"ORDER BY delivered DESC, ref LIMIT ?", [*params, key, limit]).fetchall()
    return [{**dict(r), "pod": bool(r["pod"]), "on_time": bool(r["on_time"])} for r in rows], total


def fact_rows(conn: sqlite3.Connection, filters: dict) -> list:
    """Flat fact table for Power BI: one row per delivered shipment with the
    lane, week and on-time flag precomputed, so no DAX is needed to start."""
    where, params = _where(filters)
    rows = conn.execute(
        f"SELECT ref AS reference, customer, origin, destination, "
        f"origin || ' to ' || destination AS lane, service, pickup AS pickup_date, "
        f"promised AS promised_date, delivered AS delivered_date, "
        f"date(delivered, 'weekday 0', '-6 days') AS week_of, "
        f"CASE WHEN delivered <= promised THEN 1 ELSE 0 END AS on_time, "
        f"CAST(julianday(delivered) - julianday(pickup) AS INTEGER) AS transit_days, "
        f"CAST(julianday(delivered) - julianday(promised) AS INTEGER) AS days_vs_promise, "
        f"pod AS pod_received FROM lane_shipments WHERE {where} ORDER BY delivered, ref",
        params).fetchall()
    return [dict(r) for r in rows]


# ---------- sample history ----------
_LANES = [("Toronto", "Vancouver", "Intermodal", 6), ("Concord", "Montreal", "LTL", 2),
          ("Mississauga", "Chicago", "Truckload", 3), ("Montreal", "Calgary", "Intermodal", 6),
          ("Concord", "Halifax", "LTL", 4), ("Brampton", "Detroit", "Truckload", 2),
          ("Vancouver", "Toronto", "Intermodal", 6), ("Concord", "Ottawa", "LTL", 2),
          ("Toronto", "Montreal", "Truckload", 2), ("Hamilton", "Atlanta", "Truckload", 4),
          ("Concord", "Winnipeg", "LTL", 4), ("Calgary", "Toronto", "Intermodal", 5)]
_CUSTOMERS = ["Northfield Foods", "Harbour Paper", "Lakeshore Auto Parts", "Ridgeway Lumber",
              "Bayview Pharma", "Ironbridge Steel", "Pacific Home Goods", "Maple Grove Foods"]


def seed_history(conn: sqlite3.Connection, today: date) -> int:
    """Eight weeks of deterministic made-up delivery history, so the report
    has something honest to show before the first real import. The
    Vancouver to Toronto lane runs late on purpose: a report where every
    lane is green teaches nobody anything."""
    rng = random.Random(20261219)
    rows = []
    for i in range(1, 161):
        origin, destination, service, transit = _LANES[rng.randrange(len(_LANES))]
        customer = _CUSTOMERS[rng.randrange(len(_CUSTOMERS))]
        pickup = today - timedelta(days=rng.randrange(3, 60))
        promised = pickup + timedelta(days=transit + rng.choice((0, 0, 1)))
        late_bias = (0, 0, 1, 1, 2, 3) if (origin, destination) == ("Vancouver", "Toronto") \
            else (-2, -1, -1, 0, 0, 0, 0, 1)
        delivered = promised + timedelta(days=rng.choice(late_bias))
        if delivered > today:                       # still on the road
            status, delivered = "In transit", None
        else:
            status = "Delivered"
        pod = 1 if status == "Delivered" and rng.random() < 0.92 else 0
        rows.append((f"HIST-{i:05d}", customer, origin, destination, service,
                     pickup.isoformat(), promised.isoformat(),
                     delivered.isoformat() if delivered else None, status, pod, "seed", None))
    conn.executemany(
        "INSERT OR IGNORE INTO lane_shipments(ref,customer,origin,destination,service,pickup,"
        "promised,delivered,status,pod,source,batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)
