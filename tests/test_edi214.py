"""EDI 214 feed: parsing, validation, idempotency and the review queue."""
import pytest

from app import edi214

HDR_TEXT = {"Content-Type": "text/plain"}


def interchange(ref="CLK-48208", code="AF", day="20261219", clock="0815",
                sender="CARRIER", isa_control="000000101", gs_control="101",
                st_control="0001", extra=(), at7=None, b10=None):
    """A well-formed interchange; tests break one thing at a time."""
    body = [b10 or f"B10*{ref}*PRO-99120*CLKX", "LX*1",
            at7 or f"AT7*{code}*NS*{day}*{clock}*LT", "MS1*Toronto*ON*CA", *extra]
    segs = [f"ISA*00*          *00*          *ZZ*{sender:<15}*ZZ*CLK            "
            f"*261219*0815*^*00401*{isa_control}*0*P*:",
            f"GS*QM*{sender}*CLK*20261219*0815*{gs_control}*X*004010",
            f"ST*214*{st_control}", *body,
            f"SE*{len(body) + 2}*{st_control}", f"GE*1*{gs_control}", f"IEA*1*{isa_control}"]
    return "~\n".join(segs) + "~\n"


def post(client, text):
    return client.post("/api/edi/214", content=text, headers=HDR_TEXT)


def status_of(client, ref):
    return next(s["status"] for s in client.get("/api/shipments?include_cancelled=true").json()["shipments"]
                if s["ref"] == ref)


# ---- parser (pure) ----------------------------------------------------------
def test_parser_accepts_a_well_formed_interchange():
    parsed = edi214.parse(interchange())
    assert parsed.errors == [] and parsed.sender.strip() == "CARRIER"
    ev = parsed.transactions[0].events[0]
    assert (ev.ref, ev.code, ev.city) == ("CLK-48208", "AF", "Toronto")
    assert ev.event_at.isoformat() == "2026-12-19T08:15:00"


@pytest.mark.parametrize("broken,needle", [
    (interchange().replace("ST*214", "ST*204"), "must be 214"),
    (interchange().replace("GS*QM", "GS*SM"), "must be QM"),
    (interchange().replace("SE*6*0001", "SE*9*0001"), "SE01 says"),
    (interchange().replace("SE*6*0001", "SE*6*9999"), "does not match ST02"),
    (interchange().replace("IEA*1*000000101", "IEA*1*000000999"), "does not match ISA13"),
    (interchange().replace("GE*1*101", "GE*2*101"), "GE01 says"),
    ("hello", "must start with an ISA"),
    ("", "Empty message"),
])
def test_envelope_errors_reject_everything(broken, needle):
    parsed = edi214.parse(broken)
    assert any(needle in e for e in parsed.errors), parsed.errors


@pytest.mark.parametrize("kwargs,needle", [
    ({"code": "ZZ"}, "not in this 214 profile"),
    ({"day": "20261340"}, "not a real calendar date"),
    ({"day": "19-12-2026"}, "CCYYMMDD"),
    ({"clock": "2460"}, "HHMM"),
    ({"ref": "48208"}, "CLK-12345"),
    ({"extra": ["ZZ9*surprise"]}, "not part of this 214 profile"),
    ({"b10": "B10*CLK-48208*PRO-1*TOOLONGSCAC"}, "SCAC"),
])
def test_transaction_errors_reject_the_transaction(kwargs, needle):
    parsed = edi214.parse(interchange(**kwargs))
    assert parsed.errors == []
    txn = parsed.transactions[0]
    assert txn.events == [] and any(needle in e for e in txn.errors), txn.errors


def test_multiple_status_details_in_one_transaction():
    text = interchange(extra=["LX*2", "AT7*X4*NS*20261219*1200*LT", "MS1*Montreal*QC*CA"])
    parsed = edi214.parse(text)
    assert [e.code for e in parsed.transactions[0].events] == ["AF", "X4"]


# ---- applying messages ------------------------------------------------------
def test_departed_pickup_moves_a_booking_in_transit_and_records_history(client):
    r = post(client, interchange())
    assert r.status_code == 200 and r.json()["summary"] == {"accepted": 1, "duplicate": 0, "rejected": 0}
    assert status_of(client, "CLK-48208") == "In transit"
    history = client.get("/api/shipments/CLK-48208").json()["history"]
    assert history[0]["action"] == "edi_af" and "EDI" in history[0]["actor"]


def test_full_journey_to_delivered_does_not_invent_a_pod(client):
    post(client, interchange(code="AF", clock="0800"))
    post(client, interchange(code="X4", clock="1200", isa_control="000000102"))
    assert status_of(client, "CLK-48208") == "At terminal"
    post(client, interchange(code="D1", clock="1700", isa_control="000000103"))
    assert status_of(client, "CLK-48208") == "Delivered"
    shipment = next(s for s in client.get("/api/shipments").json()["shipments"]
                    if s["ref"] == "CLK-48208")
    assert shipment["pod"] is False      # EDI delivery does not invent a POD


def test_same_message_twice_is_a_duplicate_and_changes_nothing(client):
    post(client, interchange())
    again = post(client, interchange())
    assert again.json()["summary"] == {"accepted": 0, "duplicate": 1, "rejected": 0}
    history = client.get("/api/shipments/CLK-48208").json()["history"]
    assert [h["action"] for h in history].count("edi_af") == 1


def test_same_event_rewrapped_in_a_new_interchange_is_still_a_duplicate(client):
    post(client, interchange())
    rewrapped = post(client, interchange(isa_control="000000777", gs_control="777", st_control="0009"))
    assert rewrapped.json()["summary"]["duplicate"] == 1


def test_illegal_transition_is_rejected_to_the_review_queue(client):
    r = post(client, interchange(ref="CLK-48209", code="D1"))   # delivered before pickup
    assert r.json()["summary"]["rejected"] == 1
    assert status_of(client, "CLK-48209") == "Booked"
    review = client.get("/api/edi/review").json()["review"]
    assert len(review) == 1 and review[0]["ref"] == "CLK-48209"
    assert "cannot be applied" in review[0]["errors"][0]


def test_unknown_shipment_is_rejected_and_can_be_retried_once_it_exists(client):
    r = post(client, interchange(ref="CLK-49999", code="AF"))
    assert r.json()["summary"]["rejected"] == 1
    item = client.get("/api/edi/review").json()["review"][0]
    assert "Unknown shipment" in item["errors"][0]
    retry = client.post(f"/api/edi/review/{item['id']}", json={"action": "retry"})
    assert retry.json()["ok"] is False                  # still unknown: stays queued
    from datetime import date, timedelta
    today = date.today()
    created = client.post("/api/shipments", json={
        "reference": "CLK-49999", "service": "LTL", "customer": "Late Co", "origin": "Toronto",
        "destination": "Ottawa", "pickup": today.isoformat(),
        "eta": (today + timedelta(days=2)).isoformat()})
    assert created.status_code == 201
    retry = client.post(f"/api/edi/review/{item['id']}", json={"action": "retry"})
    assert retry.json() == {"ok": True, "status": "resolved", "results": retry.json()["results"]}
    assert status_of(client, "CLK-49999") == "In transit"
    assert client.get("/api/edi/review").json()["review"] == []
    assert client.post(f"/api/edi/review/{item['id']}", json={"action": "retry"}).status_code == 409


def test_review_item_can_be_discarded(client):
    post(client, interchange(ref="CLK-48209", code="D1"))
    item = client.get("/api/edi/review").json()["review"][0]
    r = client.post(f"/api/edi/review/{item['id']}", json={"action": "discard"})
    assert r.json() == {"ok": True, "status": "discarded"}
    assert client.get("/api/edi/review").json()["review"] == []
    discarded = client.get("/api/edi/review?status=discarded").json()["review"]
    assert discarded[0]["resolved_by"] == "tester"


def test_out_of_order_status_is_rejected(client):
    post(client, interchange(code="AF", clock="1200"))
    r = post(client, interchange(code="X4", clock="0900", isa_control="000000102"))
    assert r.json()["summary"]["rejected"] == 1
    assert "Out-of-order" in r.json()["results"][0]["errors"][0]
    assert status_of(client, "CLK-48208") == "In transit"


def test_closed_shipment_rejects_further_statuses(client):
    post(client, interchange(code="CA"))                # cancel the booking
    assert status_of(client, "CLK-48208") == "Cancelled"
    r = post(client, interchange(code="AF", clock="0900", isa_control="000000102"))
    assert r.json()["summary"]["rejected"] == 1
    assert "already cancelled" in r.json()["results"][0]["errors"][0]


def test_estimated_delivery_updates_the_eta(client):
    from datetime import date, timedelta
    eta = date.today() + timedelta(days=5)
    r = post(client, interchange(code="AG", day=eta.strftime("%Y%m%d")))
    assert r.json()["summary"]["accepted"] == 1
    shipment = next(s for s in client.get("/api/shipments").json()["shipments"]
                    if s["ref"] == "CLK-48208")
    assert shipment["eta"] == eta.isoformat() and shipment["status"] == "Booked"


def test_bad_envelope_is_queued_not_applied(client):
    r = post(client, interchange().replace("SE*6*0001", "SE*9*0001"))
    assert r.json()["summary"]["rejected"] == 1
    assert status_of(client, "CLK-48208") == "Booked"
    assert len(client.get("/api/edi/review").json()["review"]) == 1


def test_feed_requires_sign_in_and_csrf_header(anon, make_client):
    assert post(anon, interchange()).status_code == 401
    from fastapi.testclient import TestClient
    from app import main
    bare = TestClient(main.app)                        # no X-Requested-With
    bare.post("/api/auth/login", json={"username": "tester", "password": "correct-horse-9"})
    assert bare.post("/api/edi/214", content=interchange(), headers=HDR_TEXT).status_code == 403


def test_sample_endpoint_produces_a_postable_message(client):
    sample = client.get("/api/edi/sample", params={"ref": "CLK-48208", "code": "AF"}).json()
    assert post(client, sample["message"]).json()["summary"]["accepted"] == 1
    assert client.get("/api/edi/sample", params={"code": "ZZ"}).status_code == 422


def test_messages_log_shows_outcomes(client):
    post(client, interchange())
    post(client, interchange(ref="CLK-48209", code="D1", isa_control="000000102"))
    outcomes = {m["ref"]: m["outcome"] for m in client.get("/api/edi/messages").json()["messages"]}
    assert outcomes == {"CLK-48208": "accepted", "CLK-48209": "rejected"}


def test_reset_clears_the_feed_and_review_queue(client):
    post(client, interchange(ref="CLK-48209", code="D1"))
    assert client.post("/api/reset").status_code == 200
    assert client.get("/api/edi/review").json()["review"] == []
    assert client.get("/api/edi/messages").json()["messages"] == []


# ---- repair regressions (reviewer findings) --------------------------------
def test_rejected_event_can_be_resent_after_the_cause_is_fixed(client):
    post(client, interchange(ref="CLK-48209", code="D1", clock="1700"))  # rejected: still Booked
    item = client.get("/api/edi/review").json()["review"][0]
    client.post(f"/api/edi/review/{item['id']}", json={"action": "discard"})
    post(client, interchange(ref="CLK-48209", code="AF", clock="0900", isa_control="000000102"))
    resent = post(client, interchange(ref="CLK-48209", code="D1", clock="1700"))
    # same D1 event time as the discarded one: re-evaluated, not "duplicate"
    assert resent.json()["summary"]["accepted"] == 1
    assert status_of(client, "CLK-48209") == "Delivered"


def test_same_unreadable_message_twice_is_one_review_item(client):
    bad = interchange().replace("SE*6*0001", "SE*9*0001")
    post(client, bad)
    post(client, bad)
    assert len(client.get("/api/edi/review").json()["review"]) == 1
    bad_code = interchange(code="ZZ")
    post(client, bad_code)
    post(client, bad_code)
    review = client.get("/api/edi/review").json()["review"]
    assert len(review) == 2
    assert {r["ref"] for r in review} == {None, "CLK-48208"}   # B10 ref survives a bad AT7


def test_future_dated_event_is_rejected_not_wedging_the_shipment(client):
    r = post(client, interchange(day="20990101"))
    assert r.json()["summary"]["rejected"] == 1
    assert "in the future" in r.json()["results"][0]["errors"][0]
    assert post(client, interchange(clock="0900", isa_control="000000102")).json()["summary"]["accepted"] == 1


def test_stale_estimated_delivery_does_not_regress_the_eta(client):
    from datetime import date, timedelta
    eta = date.today() + timedelta(days=6)
    newer = interchange(code="AG", day=eta.strftime("%Y%m%d")).replace(
        "GS*QM*CARRIER*CLK*20261219*0815", "GS*QM*CARRIER*CLK*20261219*1200")
    assert post(client, newer).json()["summary"]["accepted"] == 1
    stale_eta = date.today() + timedelta(days=3)
    stale = interchange(code="AG", day=stale_eta.strftime("%Y%m%d"), isa_control="000000102")
    r = post(client, stale)      # GS time 0815, older than the accepted estimate
    assert r.json()["summary"]["rejected"] == 1
    shipment = next(s for s in client.get("/api/shipments").json()["shipments"]
                    if s["ref"] == "CLK-48208")
    assert shipment["eta"] == eta.isoformat()


def test_retry_applies_only_the_item_being_retried(client):
    # one interchange, two transactions, both D1 while Booked
    def txn(ref, st):
        return [f"ST*214*{st}", f"B10*{ref}*PRO-1*CLKX", "LX*1",
                "AT7*D1*NS*20261219*1700*LT", "MS1*Toronto*ON*CA", f"SE*6*{st}"]
    segs = ["ISA*00*          *00*          *ZZ*CARRIER        *ZZ*CLK            "
            "*261219*0815*^*00401*000000201*0*P*:",
            "GS*QM*CARRIER*CLK*20261219*0815*201*X*004010",
            *txn("CLK-48208", "0001"), *txn("CLK-48209", "0002"),
            "GE*2*201", "IEA*1*000000201"]
    post(client, "~\n".join(segs) + "~\n")
    items = client.get("/api/edi/review").json()["review"]
    assert len(items) == 2
    for ref in ("CLK-48208", "CLK-48209"):      # pick both up via the desk
        client.post(f"/api/shipments/{ref}/action", json={"action": "pick"})
    first = next(i for i in items if i["ref"] == "CLK-48208")
    assert client.post(f"/api/edi/review/{first['id']}", json={"action": "retry"}).json()["ok"]
    assert status_of(client, "CLK-48208") == "Delivered"
    assert status_of(client, "CLK-48209") == "In transit"     # sibling untouched
    assert len(client.get("/api/edi/review").json()["review"]) == 1


def test_parse_error_review_item_explains_retry_cannot_work(client):
    post(client, interchange().replace("SE*6*0001", "SE*9*0001"))
    item = client.get("/api/edi/review").json()["review"][0]
    r = client.post(f"/api/edi/review/{item['id']}", json={"action": "retry"}).json()
    assert r["ok"] is False and "correct" in r["results"][0]["errors"][0]


def test_leading_zero_counts_and_nested_envelope_segments(client):
    ok = interchange().replace("SE*6*0001", "SE*06*0001").replace("GE*1*101", "GE*01*101") \
        .replace("IEA*1*000000101", "IEA*01*000000101")
    assert post(client, ok).json()["summary"]["accepted"] == 1
    nested = interchange(ref="CLK-48209", extra=["ST*214*0002"])
    r = post(client, nested)
    assert r.json()["summary"]["rejected"] == 1
    assert "Envelope segment" in r.json()["results"][0]["errors"][0]
