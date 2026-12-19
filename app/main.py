"""EDI 214 feed and lane performance reporting: a standalone internal tool.

Two features, one small app: a simulated X12 214 carrier status feed applied
to a minimal registry of tracked shipments, and SQL lane-performance reports
over imported delivery history. All data is made-up sample data. This project
is independent of any exceptions-desk application: it has its own database,
schema and settings (ELR_* environment variables).
"""
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response

from app import edi214, reports
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

log = logging.getLogger("elr")

SERVICES = ("LTL", "Truckload", "Intermodal")
REF_RE = re.compile(r"CLK-[0-9]{5}")          # used with fullmatch, ASCII digits only
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
USER_RE = re.compile(r"[a-z0-9_.-]{3,30}")
IN_FLIGHT = ("In transit", "At terminal", "At rail ramp")
CLOSED = ("Delivered", "Cancelled")
MAX_PLACE = 60            # longest origin, destination or customer name
MAX_TRANSIT_DAYS = 120    # ETA may not be further than this after pickup
MAX_BODY = 32 * 1024      # largest request body accepted (bytes, from Content-Length)
MAX_IMPORT_BODY = 1024 * 1024   # EDI interchanges and CSV imports get a larger, still bounded, limit
IMPORT_PATHS = ("/api/edi/214", "/api/reports/import")
COOKIE = "elr_session"
SESSION_HOURS = 8
MAX_SESSIONS_PER_USER = 10
MAX_FAILS, LOCK_SECONDS = 5, 300      # failed logins per username and address
IP_MAX_FAILS = 30                     # failed logins from one address, any username
USER_MAX_FAILS = 25                   # failed logins for one username, any address
REGISTER_LIMIT, REGISTER_WINDOW = 20, 600
SCRYPT_N = 2 ** 14        # password hashing cost (lowered in tests)
COMMON = {"password123", "1234567890", "qwertyuiop", "password12", "iloveyou12",
          "letmein123", "welcome123", "admin12345", "changeme123", "0123456789",
          "1q2w3e4r5t", "password1234", "qwerty12345", "abcdefghij", "1234567891",
          "passw0rd123", "adminadmin", "trustno1234", "football123", "monkey1234"}

# ref, service, origin, destination, customer, pickup offset, eta offset, status, pod
SEED = [
    ("CLK-48201", "Intermodal", "Toronto", "Vancouver", "Northfield Foods", -6, 1, "In transit", 0),
    ("CLK-48202", "LTL", "Concord", "Montreal", "Harbour Paper", -2, 0, "In transit", 0),
    ("CLK-48203", "Truckload", "Mississauga", "Chicago", "Lakeshore Auto Parts", -4, -1, "In transit", 0),
    ("CLK-48204", "Intermodal", "Montreal", "Calgary", "Ridgeway Lumber", -8, -2, "At rail ramp", 0),
    ("CLK-48205", "LTL", "Concord", "Halifax", "Bayview Pharma", -5, -1, "Delivered", 0),
    ("CLK-48206", "Truckload", "Brampton", "Detroit", "Ironbridge Steel", -1, 1, "In transit", 0),
    ("CLK-48207", "Intermodal", "Vancouver", "Toronto", "Pacific Home Goods", -3, 4, "In transit", 0),
    ("CLK-48208", "LTL", "Concord", "Winnipeg", "Maple Grove Foods", 0, 3, "Booked", 0),
    ("CLK-48209", "Truckload", "Toronto", "Montreal", "Northfield Foods", 0, 1, "Booked", 0),
    ("CLK-48210", "LTL", "Concord", "Ottawa", "Harbour Paper", -3, -1, "Delivered", 1),
    ("CLK-48211", "Intermodal", "Calgary", "Toronto", "Ridgeway Lumber", -7, -1, "Delivered", 1),
    ("CLK-48212", "Truckload", "Hamilton", "Atlanta", "Lakeshore Auto Parts", -2, 2, "In transit", 0),
    ("CLK-48213", "LTL", "Concord", "Moncton", "Bayview Pharma", -4, 0, "At terminal", 0),
    ("CLK-48214", "Intermodal", "Toronto", "Winnipeg", "Ironbridge Steel", -5, -3, "Delivered", 0),
]


# ---------- settings (read at call time so tests can change them) ----------
def env_on(name: str, default: str) -> bool:
    return os.environ.get(name, default) == "1"


def registration_open() -> bool:
    return env_on("ELR_ALLOW_REGISTRATION", "1")


def reset_allowed() -> bool:
    return env_on("ELR_ALLOW_RESET", "1")


def today() -> date:
    """The business date. Set ELR_TZ (for example America/Toronto) so the server's
    own timezone does not decide when a shipment becomes late."""
    tz = os.environ.get("ELR_TZ")
    return datetime.now(ZoneInfo(tz)).date() if tz else date.today()


def client_ip(request: Request) -> str:
    if env_on("ELR_TRUST_PROXY", "0"):
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd.strip():
            return fwd.split(",")[-1].strip()[:64]   # rightmost: the one our proxy appended
    return request.client.host if request.client else "unknown"


def secure_cookie(request: Request) -> bool:
    setting = os.environ.get("ELR_COOKIE_SECURE")
    if setting in ("1", "0"):
        return setting == "1"
    proto = request.url.scheme
    if env_on("ELR_TRUST_PROXY", "0"):
        proto = request.headers.get("x-forwarded-proto", proto)
    return proto == "https"


# ---------- in-memory rate limiting ----------
class Limiter:
    """Sliding-window failure counters, kept in memory (per process, reset on restart).
    The number of keys is capped so random usernames cannot grow it without limit."""

    def __init__(self, max_keys: int = 10_000, max_window: int = 3600):
        self.hits: dict[str, list[float]] = {}
        self.max_keys, self.max_window = max_keys, max_window

    def recent(self, key: str, window: float) -> int:
        now = time.time()
        kept = [t for t in self.hits.get(key, []) if now - t < window]
        if kept:
            self.hits[key] = kept
        else:
            self.hits.pop(key, None)
        return len(kept)

    def locked(self, key: str, limit: int, window: float) -> bool:
        return self.recent(key, window) >= limit

    def hit(self, key: str) -> None:
        if key not in self.hits and len(self.hits) >= self.max_keys:
            self._prune()
        self.hits.setdefault(key, []).append(time.time())

    def clear(self, key: str | None = None) -> None:
        if key is None:
            self.hits.clear()
        else:
            self.hits.pop(key, None)

    def _prune(self) -> None:
        cutoff = time.time() - self.max_window
        for k in [k for k, v in self.hits.items() if not v or v[-1] < cutoff]:
            del self.hits[k]
        if len(self.hits) >= self.max_keys:           # still full: drop the oldest quarter
            for k in sorted(self.hits, key=lambda k: self.hits[k][-1])[: self.max_keys // 4]:
                del self.hits[k]


FAILS = Limiter()


# ---------- app, security headers, error shapes ----------
def csrf(request: Request):
    """Block cross-site writes. Browsers cannot add this header to a cross-site form,
    and a cross-origin fetch carrying it needs a CORS preflight that we never grant.
    As a second layer, a request that names an Origin must come from our own host."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    if request.headers.get("x-requested-with") != "XMLHttpRequest":
        raise HTTPException(403, "Missing X-Requested-With header.")
    origin = request.headers.get("origin")
    if origin is not None:
        extra = {h.strip().lower() for h in os.environ.get("ELR_ALLOWED_ORIGINS", "").split(",") if h.strip()}
        allowed = {request.headers.get("host", "").lower()} | extra
        host = urlparse(origin).netloc.lower()
        if not host or host not in allowed:
            raise HTTPException(403, "Cross-origin request blocked.")


@asynccontextmanager
async def lifespan(_app):
    today()          # fails at startup, not on the first request, if ELR_TZ is not a real timezone
    init_db()
    yield


_docs = os.environ.get("ELR_DOCS") == "1"      # API docs are off unless asked for
app = FastAPI(title="EDI Lane Reporting", dependencies=[Depends(csrf)], lifespan=lifespan,
              docs_url="/docs" if _docs else None, redoc_url=None,
              openapi_url="/openapi.json" if _docs else None)

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
           "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
           "Permissions-Policy": "geolocation=(), camera=(), microphone=()"}


@app.middleware("http")
async def guard(request: Request, call_next):
    length = request.headers.get("content-length", "")
    limit = MAX_IMPORT_BODY if request.url.path in IMPORT_PATHS else MAX_BODY
    if length.isdigit() and int(length) > limit:
        response = JSONResponse({"detail": "Request body too large."}, status_code=413)
    else:
        response = await call_next(request)
    for k, v in HEADERS.items():
        response.headers.setdefault(k, v)
    if request.url.path.startswith("/api/") or request.url.path == "/healthz":
        response.headers["Cache-Control"] = "no-store"
    proto = request.url.scheme
    if env_on("ELR_TRUST_PROXY", "0"):
        proto = request.headers.get("x-forwarded-proto", proto)
    if proto == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError):
    """One error shape for every 422: {"detail": {"errors": {field: message}}}."""
    errors: dict[str, str] = {}
    for e in exc.errors():
        name = next((str(p) for p in reversed(e["loc"]) if isinstance(p, str) and p != "body"), "body")
        errors.setdefault(name, "Required." if e["type"] == "missing" else "Invalid value.")
    return JSONResponse({"detail": {"errors": errors}}, status_code=422)


# ---------- database ----------
def db_path() -> str:
    return os.environ.get("ELR_DB", "edi-lane.db")


@contextmanager
def db():
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def migrate(conn: sqlite3.Connection) -> None:
    """This project's own schema, versioned with PRAGMA user_version.
    Version 1 creates every table; a database from a newer version is refused."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > 1:
        raise RuntimeError("This database was made by a newer version of the app.")
    if version < 1:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS shipments (
                ref TEXT PRIMARY KEY, service TEXT NOT NULL, origin TEXT NOT NULL,
                destination TEXT NOT NULL, customer TEXT NOT NULL,
                pickup TEXT NOT NULL, eta TEXT NOT NULL, status TEXT NOT NULL,
                pod INTEGER NOT NULL DEFAULT 0)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
                pw_hash TEXT NOT NULL, role TEXT NOT NULL, created TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT NOT NULL, at TEXT NOT NULL,
                actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')""")
        # EDI 214 feed: every first-seen status event (accepted or rejected),
        # plus the review queue a human works when a message is rejected.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS edi_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, dedupe_key TEXT UNIQUE NOT NULL,
                sender TEXT NOT NULL, isa_control TEXT NOT NULL, gs_control TEXT NOT NULL,
                st_control TEXT NOT NULL, ref TEXT NOT NULL, status_code TEXT NOT NULL, sent_at TEXT NOT NULL DEFAULT '',
                event_at TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL, received_at TEXT NOT NULL)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS edi_review (
                id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER,
                ref TEXT, sender TEXT NOT NULL DEFAULT '', errors TEXT NOT NULL,
                raw TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL, resolved_at TEXT, resolved_by TEXT)""")
        # Lane performance history (see reports.py), apart from tracked shipments.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS lane_shipments (
                ref TEXT PRIMARY KEY, customer TEXT NOT NULL, origin TEXT NOT NULL,
                destination TEXT NOT NULL, service TEXT NOT NULL, pickup TEXT NOT NULL,
                promised TEXT NOT NULL, delivered TEXT, status TEXT NOT NULL,
                pod INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL, batch_id INTEGER)""")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS import_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor TEXT NOT NULL,
                rows_total INTEGER NOT NULL, imported INTEGER NOT NULL, rejected INTEGER NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS events_ref ON events(ref)")
        conn.execute("CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS lane_delivered ON lane_shipments(delivered)")
        conn.execute("CREATE INDEX IF NOT EXISTS edi_ref ON edi_messages(ref)")
        conn.execute("PRAGMA user_version = 1")


def seed(conn: sqlite3.Connection) -> None:
    t = today()
    conn.executemany(
        "INSERT INTO shipments(ref,service,origin,destination,customer,pickup,eta,status,pod) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        [(r, s, o, d, c, (t + timedelta(days=p)).isoformat(), (t + timedelta(days=e)).isoformat(), st, pod)
         for r, s, o, d, c, p, e, st, pod in SEED])


def init_db(reset: bool = False) -> None:
    with db() as conn:
        migrate(conn)
        if reset:       # one transaction: readers never see a missing table
            for table in ("events", "shipments", "edi_review", "edi_messages",
                          "lane_shipments", "import_batches"):
                conn.execute(f"DELETE FROM {table}")
            seed(conn)
            reports.seed_history(conn, today())
        elif env_on("ELR_SEED", "1"):
            if conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 0:
                seed(conn)
            if conn.execute("SELECT COUNT(*) FROM lane_shipments").fetchone()[0] == 0:
                reports.seed_history(conn, today())


def record(conn: sqlite3.Connection, ref: str, actor: str, action: str, detail: str = "") -> None:
    conn.execute("INSERT INTO events(ref, at, actor, action, detail) VALUES (?,?,?,?,?)",
                 (ref, datetime.now(timezone.utc).isoformat(timespec="seconds"), actor, action, detail))


# ---------- tracked shipments (the registry EDI statuses apply to) ----------
def serialize(row: sqlite3.Row, on: date) -> dict:
    d = {k: row[k] for k in ("ref", "service", "origin", "destination", "customer",
                            "pickup", "eta", "status")}
    d["pod"] = bool(row["pod"])
    return d


def apply_action(status: str, pod: int, action: str):
    """Manual workflow moves. Returns the new (status, pod), or None if not allowed."""
    if action == "pick" and status == "Booked":
        return "In transit", pod
    if action == "done" and status in IN_FLIGHT:
        return "Delivered", pod
    if action == "pod" and status == "Delivered" and not pod:
        return status, 1
    if action == "cancel" and status == "Booked":
        return "Cancelled", pod
    return None


class NewShipment(BaseModel):
    reference: str
    service: str
    origin: str
    destination: str
    pickup: str
    eta: str
    customer: str = ""


def parse_date(text: str) -> date | None:
    """Strict YYYY-MM-DD only (fromisoformat alone also accepts 20300101 and week dates)."""
    text = text.strip()
    if not DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def has_control(text: str) -> bool:
    return any(unicodedata.category(ch).startswith("C") for ch in text)


def check_place(value: str, what: str, errors: dict, key: str) -> None:
    value = value.strip()
    if not value:
        errors[key] = f"Enter {what}."
    elif len(value) > MAX_PLACE:
        errors[key] = f"Keep it under {MAX_PLACE + 1} characters."
    elif has_control(value):
        errors[key] = "Remove special control characters."


def check_eta(pickup: date, eta: date | None, errors: dict) -> None:
    if eta is None:
        return
    if eta <= pickup:
        errors["eta"] = "ETA must be after pickup."
    elif (eta - pickup).days > MAX_TRANSIT_DAYS:
        errors["eta"] = f"ETA is more than {MAX_TRANSIT_DAYS} days after pickup."


def validate(p: NewShipment, existing: set[str]) -> dict[str, str]:
    errors: dict[str, str] = {}
    ref = p.reference.strip()
    if not REF_RE.fullmatch(ref):
        errors["reference"] = "Use the format CLK-12345."
    elif ref in existing:
        errors["reference"] = "This reference already exists."
    if p.service not in SERVICES:
        errors["service"] = "Choose LTL, Truckload or Intermodal."
    check_place(p.origin, "an origin", errors, "origin")
    check_place(p.destination, "a destination", errors, "destination")
    if "destination" not in errors and "origin" not in errors \
            and p.origin.strip().lower() == p.destination.strip().lower():
        errors["destination"] = "Destination must differ from origin."
    if p.customer.strip():
        check_place(p.customer, "a customer", errors, "customer")
    pickup, eta = parse_date(p.pickup), parse_date(p.eta)
    if pickup is None:
        errors["pickup"] = "Choose a pickup date."
    elif pickup < today():
        errors["pickup"] = "Pickup can't be in the past."
    if eta is None:
        errors["eta"] = "Choose an ETA."
    if pickup:
        check_eta(pickup, eta, errors)
    return errors


# ---------- authentication ----------
def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=SCRYPT_N, r=8, p=1, dklen=32)
    return f"scrypt${SCRYPT_N}${salt.hex()}${h.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, n, salt, h = stored.split("$")
        calc = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=int(n), r=8, p=1, dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(calc.hex(), h)


DUMMY_HASH = hash_password("dummy-password-for-timing")  # equalises time for unknown users


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def check_username(u: str) -> dict[str, str]:
    if not USER_RE.fullmatch(u):
        return {"username": "Use 3 to 30 letters, numbers, dots, dashes or underscores."}
    return {}


def check_password(pw: str, username: str) -> dict[str, str]:
    if len(pw) < 10:
        return {"password": "Use at least 10 characters."}
    if len(pw) > 128:
        return {"password": "Use at most 128 characters."}
    if username and username in pw.lower():
        return {"password": "Password must not contain your username."}
    if pw.lower() in COMMON:
        return {"password": "That password is too common."}
    if not pw.strip() or len(set(pw)) < 5:
        return {"password": "Use a more varied password."}
    return {}


def new_session(conn: sqlite3.Connection, user_id: int) -> str:
    token = secrets.token_urlsafe(32)   # only its SHA-256 is stored
    conn.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
    conn.execute(            # keep the newest sessions only, so one account cannot pile up tokens
        "DELETE FROM sessions WHERE user_id=? AND token_hash NOT IN "
        "(SELECT token_hash FROM sessions WHERE user_id=? ORDER BY expires DESC LIMIT ?)",
        (user_id, user_id, MAX_SESSIONS_PER_USER - 1))
    conn.execute("INSERT INTO sessions VALUES (?,?,?)",
                 (sha(token), user_id, time.time() + SESSION_HOURS * 3600))
    return token


def set_cookie(request: Request, response: Response, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=SESSION_HOURS * 3600, httponly=True,
                        samesite="lax", secure=secure_cookie(request), path="/")


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    if not token:
        raise HTTPException(401, "Sign in to continue.")
    with db() as conn:
        row = conn.execute(
            "SELECT u.id, u.username, u.role, u.active, s.expires FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?", (sha(token),)).fetchone()
        if row is not None and (row["expires"] < time.time() or not row["active"]):
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (sha(token),))
            conn.commit()
            row = None
    if row is None:
        raise HTTPException(401, "Your session has expired. Sign in again.")
    return {"id": row["id"], "username": row["username"], "role": row["role"]}


def require_admin(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(403, "Admin access required.")
    return user


class Credentials(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


@app.get("/healthz")
def healthz():
    with db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"ok": True}


@app.get("/api/config")
def config():
    return {"registration": registration_open(), "reset": reset_allowed(), "services": list(SERVICES)}


@app.post("/api/auth/register", status_code=201)
def register(c: Credentials, request: Request, response: Response):
    ip = client_ip(request)
    if FAILS.locked(f"register:{ip}", REGISTER_LIMIT, REGISTER_WINDOW):
        raise HTTPException(429, "Too many sign-ups from this address. Try again later.")
    FAILS.hit(f"register:{ip}")
    if not registration_open():
        raise HTTPException(403, "Sign-up is closed. Ask an administrator for an account.")
    username = c.username.strip().lower()
    errors = {**check_username(username), **check_password(c.password, username)}
    if errors:
        raise HTTPException(422, detail={"errors": errors})
    admins = {a.strip().lower() for a in os.environ.get("ELR_ADMINS", "").split(",") if a.strip()}
    role = "admin" if username in admins else "analyst"
    pw_hash = hash_password(c.password)
    with db() as conn:
        try:
            cur = conn.execute("INSERT INTO users(username, pw_hash, role, created) VALUES (?,?,?,?)",
                               (username, pw_hash, role, today().isoformat()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, detail={"errors": {"username": "That username is taken."}})
        token = new_session(conn, cur.lastrowid)
    set_cookie(request, response, token)
    return {"username": username, "role": role}


@app.post("/api/auth/login")
def login(c: Credentials, request: Request, response: Response):
    username = c.username.strip().lower()
    ip = client_ip(request)
    keys = (f"login:{username[:64]}:{ip}", f"login-ip:{ip}", f"login-user:{username[:64]}")
    limits = (MAX_FAILS, IP_MAX_FAILS, USER_MAX_FAILS)
    if any(FAILS.locked(k, n, LOCK_SECONDS) for k, n in zip(keys, limits)):
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        too_long = len(c.password) > 128
        ok = verify_password("x" if too_long else c.password, row["pw_hash"] if row else DUMMY_HASH)
        if not (row and ok and not too_long and row["active"]):
            for k in keys:
                FAILS.hit(k)
            log.warning("failed login for %r from %s", username[:64], ip)
            raise HTTPException(401, "Invalid username or password.")
        FAILS.clear(keys[0])
        FAILS.clear(keys[2])
        token = new_session(conn, row["id"])
    set_cookie(request, response, token)
    return {"username": row["username"], "role": row["role"]}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token:
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (sha(token),))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.post("/api/auth/logout-all")
def logout_all(response: Response, user: dict = Depends(current_user)):
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.post("/api/auth/password")
def change_password(body: PasswordChange, request: Request, response: Response,
                    user: dict = Depends(current_user)):
    """Needs the current password. Ends every other session, so a stolen cookie stops working."""
    key = f"password:{user['id']}"
    if FAILS.locked(key, MAX_FAILS, LOCK_SECONDS):
        raise HTTPException(429, "Too many failed attempts. Try again in a few minutes.")
    with db() as conn:
        row = conn.execute("SELECT pw_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
        if len(body.current_password) > 128 or not verify_password(body.current_password, row["pw_hash"]):
            FAILS.hit(key)
            raise HTTPException(401, "Current password is incorrect.")
        errors = check_password(body.new_password, user["username"])
        if not errors and body.new_password == body.current_password:
            errors = {"password": "Choose a password you have not used before."}
        if errors:
            raise HTTPException(422, detail={"errors": {"new_password": errors["password"]}})
        conn.execute("UPDATE users SET pw_hash = ? WHERE id = ?", (hash_password(body.new_password), user["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        token = new_session(conn, user["id"])
    FAILS.clear(key)
    set_cookie(request, response, token)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user: dict = Depends(current_user)):
    return {"username": user["username"], "role": user["role"]}


# ---------- tracked shipments API ----------
@app.get("/api/shipments")
def list_shipments(
    include_cancelled: bool = True,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict = Depends(current_user),
):
    """Tracked shipments EDI statuses can apply to, newest ETA last."""
    with db() as conn:
        rows = conn.execute("SELECT * FROM shipments ORDER BY eta, ref").fetchall()
    items = [serialize(r, today()) for r in rows
             if include_cancelled or r["status"] != "Cancelled"]
    return {"shipments": items[offset: offset + limit], "total": len(items)}


def csv_safe(value) -> str:
    """Stop spreadsheet formula injection: a cell starting with = + - @ is read as a formula."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def get_row(conn: sqlite3.Connection, ref: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM shipments WHERE ref=?", (ref,)).fetchone() \
        if REF_RE.fullmatch(ref) else None
    if row is None:
        raise HTTPException(404, "Shipment not found.")
    return row


@app.get("/api/shipments/{ref}")
def shipment_detail(ref: str, user: dict = Depends(current_user)):
    with db() as conn:
        row = get_row(conn, ref)
        history = conn.execute(
            "SELECT at, actor, action, detail FROM events WHERE ref=? ORDER BY id DESC LIMIT 50", (ref,)).fetchall()
    return {**serialize(row, today()), "history": [dict(h) for h in history]}


@app.post("/api/shipments", status_code=201)
def create_shipment(p: NewShipment, user: dict = Depends(current_user)):
    ref = p.reference.strip()
    with db() as conn:
        existing = {r[0] for r in conn.execute("SELECT ref FROM shipments WHERE ref=?", (ref,))}
        errors = validate(p, existing)
        if errors:
            raise HTTPException(status_code=422, detail={"errors": errors})
        try:
            conn.execute(
                "INSERT INTO shipments(ref,service,origin,destination,customer,pickup,eta,status,pod) "
                "VALUES (?,?,?,?,?,?,?,?,0)",
                (ref, p.service, p.origin.strip(), p.destination.strip(), p.customer.strip() or "New customer",
                 parse_date(p.pickup).isoformat(), parse_date(p.eta).isoformat(), "Booked"))
        except sqlite3.IntegrityError:       # two people created the same reference at once
            raise HTTPException(422, detail={"errors": {"reference": "This reference already exists."}})
        record(conn, ref, user["username"], "created", f"{p.origin.strip()} to {p.destination.strip()}")
        row = get_row(conn, ref)
    return serialize(row, today())


class Action(BaseModel):
    action: Literal["pick", "done", "pod", "cancel"]


@app.post("/api/shipments/{ref}/action")
def shipment_action(ref: str, body: Action, user: dict = Depends(current_user)):
    with db() as conn:
        row = get_row(conn, ref)
        new = apply_action(row["status"], row["pod"], body.action)
        if new is None:
            raise HTTPException(409, f"Cannot apply '{body.action}' to a shipment that is {row['status'].lower()}.")
        # the WHERE clause makes a double click or two people at once apply only once
        done = conn.execute("UPDATE shipments SET status=?, pod=? WHERE ref=? AND status=? AND pod=?",
                            (new[0], new[1], ref, row["status"], row["pod"]))
        if done.rowcount != 1:
            raise HTTPException(409, "This shipment was just changed by someone else. Reload and try again.")
        record(conn, ref, user["username"], body.action, f"{row['status']} to {new[0]}" if new[0] != row["status"] else "")
        row = get_row(conn, ref)
    return serialize(row, today())


class EtaChange(BaseModel):
    eta: str


@app.patch("/api/shipments/{ref}")
def revise_eta(ref: str, body: EtaChange, user: dict = Depends(current_user)):
    with db() as conn:
        row = get_row(conn, ref)
        if row["status"] in CLOSED:
            raise HTTPException(409, f"Cannot change the ETA of a shipment that is {row['status'].lower()}.")
        eta = parse_date(body.eta)
        errors: dict[str, str] = {}
        if eta is None:
            errors["eta"] = "Choose an ETA."
        else:
            check_eta(date.fromisoformat(row["pickup"]), eta, errors)
            if not errors and eta < today():
                errors["eta"] = "ETA can't be in the past."
        if errors:
            raise HTTPException(422, detail={"errors": errors})
        conn.execute("UPDATE shipments SET eta=? WHERE ref=?", (eta.isoformat(), ref))
        record(conn, ref, user["username"], "eta", f"{row['eta']} to {eta.isoformat()}")
        row = get_row(conn, ref)
    return serialize(row, today())


@app.post("/api/reset")
def reset(user: dict = Depends(require_admin)):
    if not reset_allowed():
        raise HTTPException(403, "Resetting data is turned off on this server.")
    init_db(reset=True)
    log.warning("sample data reset by %r", user["username"])
    return {"ok": True}



# ---------- EDI 214 status feed ----------
# Simulated carrier feed (see app/edi214.py for the exact profile). A signed-in
# analyst posts a raw interchange; each AT7 status detail is applied,
# recognised as a duplicate, or rejected into the review queue. Nothing is
# applied from a message with envelope errors.

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _edi_dedupe_key(sender: str, ev) -> str:
    # The same status event from the same sender is the same message, even if
    # the carrier re-wraps it in a new interchange with new control numbers.
    return sha("|".join([sender.strip().upper(), ev.ref, ev.code, ev.event_at.isoformat()]))


def _queue_review(conn, message_id, ref, sender, errors, raw):
    conn.execute(
        "INSERT INTO edi_review(message_id, ref, sender, errors, raw, created_at) VALUES (?,?,?,?,?,?)",
        (message_id, ref, sender, json.dumps(errors), raw[:MAX_IMPORT_BODY], _now()))


def _apply_edi_event(conn, interchange, txn, ev, actor: str, raw: str,
                     only_message_id: int | None = None) -> dict:
    """Apply, deduplicate or reject one status event. Returns its outcome.

    A previously *accepted* event is a duplicate forever. A previously
    *rejected* event is re-evaluated on every re-send, so fixing the cause
    (creating the shipment, picking it up first) and re-posting just works,
    whether or not anyone touches the review queue."""
    key = _edi_dedupe_key(interchange.sender, ev)
    seen = conn.execute("SELECT * FROM edi_messages WHERE dedupe_key=?", (key,)).fetchone()
    if only_message_id is not None and (seen is None or seen["id"] != only_message_id):
        return {"ref": ev.ref, "code": ev.code, "outcome": "duplicate",
                "detail": "Not the review item being retried; left untouched."}
    if seen is not None and seen["outcome"] == "accepted":
        return {"ref": ev.ref, "code": ev.code, "outcome": "duplicate",
                "detail": "Already received and accepted; ignored."}
    errors: list[str] = []
    if ev.code not in edi214.ETA_CODES and \
            ev.event_at > datetime.now() + timedelta(days=1):
        errors.append(f"Event time {ev.event_at.isoformat()} is in the future; "
                      "check the carrier clock or the AT703 date.")
    row = conn.execute("SELECT * FROM shipments WHERE ref=?", (ev.ref,)).fetchone()
    if row is None:
        errors.append(f"Unknown shipment reference {ev.ref}: not a tracked shipment in this app.")
    else:
        problem = edi214.transition_error(ev.code, row["status"])
        if problem:
            errors.append(problem)
        last = conn.execute(
            "SELECT MAX(event_at) FROM edi_messages WHERE ref=? AND outcome='accepted' "
            "AND status_code NOT IN ('AG','E1')", (ev.ref,)).fetchone()[0]
        if ev.code not in edi214.ETA_CODES and last and ev.event_at.isoformat() < last:
            errors.append(f"Out-of-order status: event time {ev.event_at.isoformat()} is earlier "
                          f"than the last accepted EDI event for {ev.ref} ({last}).")
        if ev.code in edi214.ETA_CODES and not errors:
            eta_errors: dict[str, str] = {}
            check_eta(date.fromisoformat(row["pickup"]), ev.event_at.date(), eta_errors)
            if eta_errors:
                errors.append("Estimated delivery date rejected: " + eta_errors["eta"])
            last_ag = conn.execute(
                "SELECT MAX(sent_at) FROM edi_messages WHERE ref=? AND outcome='accepted' "
                "AND status_code IN ('AG','E1')", (ev.ref,)).fetchone()[0]
            if last_ag and interchange.sent_at and interchange.sent_at < last_ag:
                errors.append("Stale estimated-delivery message: a newer estimate "
                              f"was already received (sent {last_ag}).")
    detail = ev.label + (f" at {ev.city}" + (f", {ev.region}" if ev.region else "") if ev.city else "")
    if errors:
        if seen is None:
            cur = conn.execute(
                "INSERT INTO edi_messages(dedupe_key,sender,isa_control,gs_control,st_control,ref,"
                "status_code,sent_at,event_at,outcome,detail,actor,received_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, interchange.sender, interchange.isa_control, interchange.gs_control,
                 txn.st_control, ev.ref, ev.code, interchange.sent_at, ev.event_at.isoformat(),
                 "rejected", "; ".join(errors), actor, _now()))
            _queue_review(conn, cur.lastrowid, ev.ref, interchange.sender, errors, raw)
        else:
            conn.execute("UPDATE edi_messages SET detail=?, actor=?, received_at=? WHERE id=?",
                         ("; ".join(errors), actor, _now(), seen["id"]))
            pending = conn.execute(
                "SELECT COUNT(*) FROM edi_review WHERE message_id=? AND status='pending'",
                (seen["id"],)).fetchone()[0]
            if not pending:      # was discarded earlier: queue it afresh
                _queue_review(conn, seen["id"], ev.ref, interchange.sender, errors, raw)
        return {"ref": ev.ref, "code": ev.code, "outcome": "rejected", "errors": errors}
    _label, target, _allowed = edi214.STATUS_CODES[ev.code]
    new_status = target or row["status"]
    if ev.code in edi214.ETA_CODES:
        conn.execute("UPDATE shipments SET eta=? WHERE ref=?",
                     (ev.event_at.date().isoformat(), ev.ref))
        detail += f": ETA {row['eta']} to {ev.event_at.date().isoformat()}"
    elif new_status != row["status"]:
        done = conn.execute("UPDATE shipments SET status=? WHERE ref=? AND status=?",
                            (new_status, ev.ref, row["status"]))
        if done.rowcount != 1:
            raise HTTPException(409, "This shipment was just changed by someone else. Reload and try again.")
        detail += f" ({row['status']} to {new_status})"
    record(conn, ev.ref, f"EDI {interchange.sender.strip() or 'carrier'}", f"edi_{ev.code.lower()}",
           detail + f" [posted by {actor}]")
    if seen is not None:        # a rejected message that now applies
        conn.execute("UPDATE edi_messages SET outcome='accepted', detail=?, actor=?, received_at=? "
                     "WHERE id=?", (detail, actor, _now(), seen["id"]))
        conn.execute("UPDATE edi_review SET status='resolved', resolved_at=?, resolved_by=? "
                     "WHERE message_id=? AND status='pending'", (_now(), actor, seen["id"]))
    else:
        conn.execute(
            "INSERT INTO edi_messages(dedupe_key,sender,isa_control,gs_control,st_control,ref,"
            "status_code,sent_at,event_at,outcome,detail,actor,received_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (key, interchange.sender, interchange.isa_control, interchange.gs_control,
             txn.st_control, ev.ref, ev.code, interchange.sent_at, ev.event_at.isoformat(),
             "accepted", detail, actor, _now()))
    return {"ref": ev.ref, "code": ev.code, "outcome": "accepted", "detail": detail,
            "status": new_status}


def process_edi(text: str, actor: str, only_message_id: int | None = None) -> dict:
    interchange = edi214.parse(text)
    results: list[dict] = []
    with db() as conn:
        def queue_once(ref, errors):
            """The same unreadable message posted twice is one review item."""
            already = conn.execute(
                "SELECT COUNT(*) FROM edi_review WHERE raw=? AND status='pending'",
                (text[:MAX_IMPORT_BODY],)).fetchone()[0]
            if not already:
                _queue_review(conn, None, ref, interchange.sender, errors, text)
            return already
        if interchange.errors:
            already = queue_once(None, interchange.errors) if only_message_id is None else 0
            results.append({"ref": None, "code": None, "outcome": "rejected",
                            "errors": interchange.errors,
                            **({"detail": "Already in the review queue."} if already else {})})
        else:
            for txn in interchange.transactions:
                if txn.errors:
                    already = queue_once(txn.ref or None, txn.errors) \
                        if only_message_id is None else 0
                    results.append({"ref": txn.ref or None, "code": None, "outcome": "rejected",
                                    "errors": txn.errors,
                                    **({"detail": "Already in the review queue."} if already else {})})
                    continue
                for ev in txn.events:
                    results.append(_apply_edi_event(conn, interchange, txn, ev, actor, text,
                                                    only_message_id))
    summary = {k: sum(1 for r in results if r["outcome"] == k)
               for k in ("accepted", "duplicate", "rejected")}
    return {"sender": interchange.sender.strip(), "isa_control": interchange.isa_control,
            "summary": summary, "results": results}


@app.post("/api/edi/214")
async def edi_feed(request: Request, user: dict = Depends(current_user)):
    body = await request.body()
    if len(body) > MAX_IMPORT_BODY:
        raise HTTPException(413, "EDI interchange too large.")
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(422, "EDI message must be UTF-8 text.")
    if not text.strip():
        raise HTTPException(422, "Empty EDI message.")
    return process_edi(text, user["username"])


@app.get("/api/edi/messages")
def edi_messages(limit: int = Query(50, ge=1, le=500), user: dict = Depends(current_user)):
    with db() as conn:
        rows = conn.execute(
            "SELECT id, sender, isa_control, st_control, ref, status_code, event_at, outcome, "
            "detail, actor, received_at FROM edi_messages ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
    return {"messages": [dict(r) for r in rows]}


@app.get("/api/edi/review")
def edi_review(status: Literal["pending", "resolved", "discarded", "all"] = "pending",
               limit: int = Query(50, ge=1, le=500), user: dict = Depends(current_user)):
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM edi_review WHERE (?='all' OR status=?) ORDER BY id DESC LIMIT ?",
            (status, status, limit)).fetchall()
    return {"review": [{**dict(r), "errors": json.loads(r["errors"])} for r in rows]}


class ReviewAction(BaseModel):
    action: Literal["retry", "discard"]


@app.post("/api/edi/review/{item_id}")
def edi_review_action(item_id: int, body: ReviewAction, user: dict = Depends(current_user)):
    with db() as conn:
        item = conn.execute("SELECT * FROM edi_review WHERE id=?", (item_id,)).fetchone()
    if item is None:
        raise HTTPException(404, "Review item not found.")
    if item["status"] != "pending":
        raise HTTPException(409, f"This review item is already {item['status']}.")
    if body.action == "discard":
        with db() as conn:
            done = conn.execute(
                "UPDATE edi_review SET status='discarded', resolved_at=?, resolved_by=? "
                "WHERE id=? AND status='pending'", (_now(), user["username"], item_id))
        if done.rowcount != 1:
            raise HTTPException(409, "This review item was just handled by someone else.")
        return {"ok": True, "status": "discarded"}
    if item["message_id"] is None:
        # The message itself could not be read (envelope/segment errors).
        # Re-reading the same bytes cannot fix that; the sender must correct
        # and re-send. Say so instead of offering a retry that never works.
        return {"ok": False, "status": "pending",
                "results": [{"ref": item["ref"], "code": None, "outcome": "rejected",
                             "errors": ["This message could not be parsed, so retrying the "
                                        "same bytes cannot succeed. Ask the sender to correct "
                                        "it and re-send, then discard this item."]}]}
    outcome = process_edi(item["raw"], user["username"], only_message_id=item["message_id"])
    mine = [r for r in outcome["results"] if r["outcome"] != "duplicate" or r.get("detail", "")
            .startswith("Already received")]
    still_bad = [r for r in mine if r["outcome"] == "rejected"]
    if still_bad:
        return {"ok": False, "status": "pending", "results": mine}
    return {"ok": True, "status": "resolved", "results": mine}


@app.get("/api/edi/sample")
def edi_sample(ref: str = "CLK-48208", code: str = "AF", user: dict = Depends(current_user)):
    """A ready-to-post sample interchange for a shipment, so the feed can be
    tried from the page without hand-counting SE segments."""
    if code not in edi214.STATUS_CODES or not REF_RE.fullmatch(ref):
        raise HTTPException(422, "Choose a known status code and a CLK-12345 reference.")
    now = datetime.now()
    day, clock = now.strftime("%Y%m%d"), now.strftime("%H%M")
    event_day = (now + timedelta(days=3)).strftime("%Y%m%d") \
        if code in edi214.ETA_CODES else day   # an ETA of today would always reject
    isa_day = now.strftime("%y%m%d")
    control = now.strftime("%H%M%S").zfill(9)
    segments = [
        f"ISA*00*          *00*          *ZZ*CARRIER        *ZZ*ELR            *{isa_day}*{clock}*^*00401*{control}*0*P*:",
        f"GS*QM*CARRIER*ELR*{day}*{clock}*101*X*004010",
        "ST*214*0001",
        f"B10*{ref}*PRO-99120*CLKX",
        "LX*1",
        f"AT7*{code}*NS*{event_day}*{clock}*LT",
        "MS1*Toronto*ON*CA",
    ]
    segments.append(f"SE*{len(segments) - 1}*0001")   # ST..SE inclusive
    segments += ["GE*1*101", f"IEA*1*{control}"]
    return {"message": "~\n".join(segments) + "~\n", "code": code,
            "label": edi214.STATUS_CODES[code][0]}


# ---------- lane performance reporting ----------
def report_filters(date_from: str, date_to: str, customer: str, origin: str,
                   destination: str, service: str) -> dict:
    filters = {}
    for key, value in (("date_from", date_from), ("date_to", date_to)):
        if value:
            parsed = parse_date(value)
            if parsed is None:
                raise HTTPException(422, detail={"errors": {key: "Use a YYYY-MM-DD date."}})
            filters[key] = parsed.isoformat()
    if filters.get("date_from") and filters.get("date_to") \
            and filters["date_from"] > filters["date_to"]:
        raise HTTPException(422, detail={"errors": {"date_to": "End date is before start date."}})
    for key, value in (("customer", customer), ("origin", origin),
                       ("destination", destination)):
        if value.strip():
            if len(value) > MAX_PLACE or has_control(value):
                raise HTTPException(422, detail={"errors": {key: "Invalid filter value."}})
            filters[key] = value.strip()
    if service.strip():
        canonical = next((x for x in SERVICES if x.lower() == service.strip().lower()), None)
        if canonical is None:
            raise HTTPException(422, detail={"errors": {"service": "Choose LTL, Truckload or Intermodal."}})
        filters["service"] = canonical
    return filters


@app.post("/api/reports/import")
async def reports_import(request: Request, user: dict = Depends(current_user)):
    body = await request.body()
    if len(body) > MAX_IMPORT_BODY:
        raise HTTPException(413, "CSV import too large.")
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(422, "CSV import must be UTF-8 text.")
    with db() as conn:
        try:
            result = reports.import_csv(conn, text, user["username"], today())
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    log.info("lane history import by %r: %s", user["username"], result["imported"])
    return result


@app.get("/api/reports/lane-performance")
def lane_performance(group_by: Literal["lane", "customer", "week", "service"] = "lane",
                     date_from: str = "", date_to: str = "", customer: str = "",
                     origin: str = "", destination: str = "", service: str = "",
                     user: dict = Depends(current_user)):
    filters = report_filters(date_from, date_to, customer, origin, destination, service)
    with db() as conn:
        out = reports.report(conn, group_by, filters)
        out["trend"] = reports.trend(conn, filters)
    return out


@app.get("/api/reports/drilldown")
def lane_drilldown(group_by: Literal["lane", "customer", "week", "service"] = "lane",
                   key: str = Query(..., max_length=140),
                   date_from: str = "", date_to: str = "", customer: str = "",
                   origin: str = "", destination: str = "", service: str = "",
                   user: dict = Depends(current_user)):
    filters = report_filters(date_from, date_to, customer, origin, destination, service)
    with db() as conn:
        rows, total = reports.drilldown(conn, group_by, key, filters)
    return {"group_by": group_by, "key": key, "shipments": rows,
            "total": total, "truncated": total > len(rows)}


def _csv_response(rows: list, fields: list, filename: str) -> Response:
    buf = io.StringIO()
    out = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    out.writeheader()
    for r in rows:
        out.writerow({k: ("" if r.get(k) is None else
                          csv_safe(r[k]) if isinstance(r[k], str) else r[k])
                      for k in fields})
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/reports/lane-performance.csv")
def lane_performance_csv(group_by: Literal["lane", "customer", "week", "service"] = "lane",
                         date_from: str = "", date_to: str = "", customer: str = "",
                         origin: str = "", destination: str = "", service: str = "",
                         user: dict = Depends(current_user)):
    """Aggregated report as CSV, one row per group: the Monday table."""
    filters = report_filters(date_from, date_to, customer, origin, destination, service)
    with db() as conn:
        data = reports.report(conn, group_by, filters)
    fields = ["group_key", "delivered", "on_time", "late", "on_time_rate",
              "avg_transit_days", "avg_days_late", "pod_received", "pod_rate"]
    return _csv_response(data["rows"], fields,
                         f"lane-performance-{group_by}-{today().isoformat()}.csv")


@app.get("/api/reports/powerbi.csv")
def powerbi_csv(date_from: str = "", date_to: str = "", customer: str = "",
                origin: str = "", destination: str = "", service: str = "",
                user: dict = Depends(current_user)):
    """Flat fact table for Power BI (Get Data > Text/CSV): one row per
    delivered shipment, lane/week/on_time precomputed."""
    filters = report_filters(date_from, date_to, customer, origin, destination, service)
    with db() as conn:
        rows = reports.fact_rows(conn, filters)
    fields = ["reference", "customer", "origin", "destination", "lane", "service",
              "pickup_date", "promised_date", "delivered_date", "week_of", "on_time",
              "transit_days", "days_vs_promise", "pod_received"]
    return _csv_response(rows, fields, f"lane-performance-fact-{today().isoformat()}.csv")


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
