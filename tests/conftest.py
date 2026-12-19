import pytest
from fastapi.testclient import TestClient

from app import main

HDR = {"X-Requested-With": "XMLHttpRequest"}
PW = "correct-horse-9"


@pytest.fixture()
def anon(tmp_path, monkeypatch):
    """A client that is not signed in, on a fresh database."""
    monkeypatch.setenv("ELR_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("ELR_ADMINS", "tester")
    for name in ("ELR_ALLOW_REGISTRATION", "ELR_ALLOW_RESET", "ELR_COOKIE_SECURE", "ELR_TRUST_PROXY",
                 "ELR_TZ", "ELR_ALLOWED_ORIGINS", "ELR_SEED"):
        monkeypatch.delenv(name, raising=False)      # a developer's own settings must not leak in
    monkeypatch.setattr(main, "SCRYPT_N", 2 ** 4)   # fast hashing for tests only
    main.FAILS.clear()
    main.init_db(reset=True)
    return TestClient(main.app, headers=HDR)


@pytest.fixture()
def client(anon):
    """A client signed in as the admin user 'tester'."""
    assert anon.post("/api/auth/register", json={"username": "tester", "password": PW}).status_code == 201
    return anon


@pytest.fixture()
def make_client(anon):
    """Factory for extra clients, each with its own cookie jar."""
    return lambda: TestClient(main.app, headers=HDR)
