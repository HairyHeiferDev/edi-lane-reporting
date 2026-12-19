"""Basic API behaviour of the standalone app: auth gate, tracked-shipment
registry, validation, workflow moves, reset and schema version."""
import sqlite3
from datetime import date, timedelta

from app import main


def test_healthz_and_config_need_no_sign_in(anon):
    assert anon.get("/healthz").json() == {"ok": True}
    cfg = anon.get("/api/config").json()
    assert cfg["registration"] is True and "LTL" in cfg["services"]


def test_everything_else_needs_sign_in(anon):
    for path in ("/api/shipments", "/api/edi/messages", "/api/edi/review",
                 "/api/reports/lane-performance"):
        assert anon.get(path).status_code == 401, path


def test_register_login_me_and_roles(anon):
    r = anon.post("/api/auth/register", json={"username": "tester", "password": "correct-horse-9"})
    assert r.status_code == 201 and r.json()["role"] == "admin"   # ELR_ADMINS in conftest
    assert anon.get("/api/auth/me").json()["username"] == "tester"
    anon.post("/api/auth/logout")
    assert anon.get("/api/auth/me").status_code == 401
    assert anon.post("/api/auth/login",
                     json={"username": "tester", "password": "wrong-password-9"}).status_code == 401
    assert anon.post("/api/auth/login",
                     json={"username": "tester", "password": "correct-horse-9"}).status_code == 200


def test_seed_tracked_shipments_are_listed(client):
    body = client.get("/api/shipments").json()
    assert body["total"] == len(main.SEED)
    refs = {s["ref"] for s in body["shipments"]}
    assert "CLK-48208" in refs
    detail = client.get("/api/shipments/CLK-48208").json()
    assert detail["status"] == "Booked" and detail["history"] == []


def test_create_shipment_validation_is_per_field(client):
    today = date.today()
    bad = client.post("/api/shipments", json={
        "reference": "nope", "service": "Air", "origin": "Toronto", "destination": "Toronto",
        "pickup": today.isoformat(), "eta": today.isoformat()})
    assert bad.status_code == 422
    errors = bad.json()["detail"]["errors"]
    assert {"reference", "service", "destination", "eta"} <= set(errors)

    good = client.post("/api/shipments", json={
        "reference": "CLK-49901", "service": "LTL", "customer": "Acme Foods",
        "origin": "Toronto", "destination": "Ottawa",
        "pickup": today.isoformat(), "eta": (today + timedelta(days=2)).isoformat()})
    assert good.status_code == 201 and good.json()["status"] == "Booked"
    dupe = client.post("/api/shipments", json={
        "reference": "CLK-49901", "service": "LTL", "origin": "Toronto",
        "destination": "Ottawa", "pickup": today.isoformat(),
        "eta": (today + timedelta(days=2)).isoformat()})
    assert dupe.status_code == 422


def test_manual_workflow_moves_and_illegal_moves(client):
    assert client.post("/api/shipments/CLK-48208/action",
                       json={"action": "done"}).status_code == 409   # not picked up yet
    assert client.post("/api/shipments/CLK-48208/action",
                       json={"action": "pick"}).json()["status"] == "In transit"
    assert client.post("/api/shipments/CLK-48208/action",
                       json={"action": "done"}).json()["status"] == "Delivered"
    assert client.post("/api/shipments/CLK-48208/action",
                       json={"action": "pod"}).json()["pod"] is True
    history = client.get("/api/shipments/CLK-48208").json()["history"]
    assert [h["action"] for h in history] == ["pod", "done", "pick"]


def test_unknown_shipment_is_404(client):
    assert client.get("/api/shipments/CLK-00000").status_code == 404
    assert client.get("/api/shipments/not-a-ref").status_code == 404


def test_reset_is_admin_only_and_restores_seed(client, make_client):
    other = make_client()
    assert other.post("/api/auth/register",
                      json={"username": "analyst1", "password": "correct-horse-9"}).status_code == 201
    assert other.post("/api/reset").status_code == 403
    client.post("/api/shipments/CLK-48208/action", json={"action": "pick"})
    assert client.post("/api/reset").status_code == 200
    assert client.get("/api/shipments/CLK-48208").json()["status"] == "Booked"


def test_fresh_database_is_schema_version_1_with_all_tables(tmp_path, monkeypatch):
    path = tmp_path / "fresh.db"
    monkeypatch.setenv("ELR_DB", str(path))
    main.init_db()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"shipments", "users", "sessions", "events", "edi_messages", "edi_review",
            "lane_shipments", "import_batches"} <= tables
    assert conn.execute("SELECT COUNT(*) FROM lane_shipments").fetchone()[0] > 100


def test_newer_database_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "newer.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.commit(); conn.close()
    monkeypatch.setenv("ELR_DB", str(path))
    try:
        main.init_db()
        raise AssertionError("expected refusal")
    except RuntimeError as exc:
        assert "newer version" in str(exc)
