"""Security basics carried over with the app shell: headers, CSRF, body
limits, password rules and session handling."""
from fastapi.testclient import TestClient

from app import main


def test_security_headers_and_no_store_on_api(client):
    r = client.get("/api/shipments")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"


def test_writes_need_the_csrf_header(anon):
    bare = TestClient(main.app)   # no X-Requested-With
    assert bare.post("/api/auth/register",
                     json={"username": "someone", "password": "correct-horse-9"}).status_code == 403


def test_cross_origin_write_is_blocked(client):
    r = client.post("/api/reset", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_oversized_body_is_refused(client):
    r = client.post("/api/edi/214", content="x" * (1024 * 1024 + 1),
                    headers={"Content-Type": "text/plain"})
    assert r.status_code == 413


def test_weak_passwords_are_rejected(anon):
    for pw in ("short", "password123", "aaaaaaaaaaaa"):
        r = anon.post("/api/auth/register", json={"username": "someone", "password": pw})
        assert r.status_code == 422, pw


def test_password_is_never_returned_and_session_cookie_is_httponly(anon):
    r = anon.post("/api/auth/register", json={"username": "tester", "password": "correct-horse-9"})
    assert "correct-horse-9" not in r.text and "pw_hash" not in r.text
    assert "httponly" in r.headers["set-cookie"].lower()


def test_login_errors_do_not_reveal_whether_user_exists(anon):
    anon.post("/api/auth/register", json={"username": "tester", "password": "correct-horse-9"})
    anon.post("/api/auth/logout")
    wrong_pw = anon.post("/api/auth/login", json={"username": "tester", "password": "nope-nope-99"})
    unknown = anon.post("/api/auth/login", json={"username": "ghost99", "password": "nope-nope-99"})
    assert wrong_pw.status_code == unknown.status_code == 401
    assert wrong_pw.json() == unknown.json()
