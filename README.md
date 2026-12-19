# EDI Lane Reporting

A standalone internal tool with two features: a simulated EDI X12 214 carrier status feed, and lane performance reporting over delivery history. It runs on its own — its own app, its own SQLite database and schema, its own settings — and does not need any other project to run or test. All data is made-up sample data.

**Stack:** Python 3.12, FastAPI, SQLite, vanilla JavaScript front end, pytest, Docker, GitHub Actions.

## What it does

- **EDI 214 status feed:** post a simulated X12 214 carrier interchange and the app applies it to a tracked shipment. Envelope and segment validation (control numbers, segment counts, known status codes, real dates), illegal or out-of-order statuses rejected, duplicates ignored (the same event re-wrapped in a new interchange is still a duplicate), and a review queue where a human can retry or discard a rejected message. Accepted statuses land in the shipment's history; an estimated-delivery (AG/E1) message revises the ETA. The exact profile is documented in `app/edi214.py`, and the page can generate a sample message to post.
- **Tracked shipments:** the minimal registry EDI statuses apply to. Add a shipment (server-validated: reference format `CLK-12345`, unique reference, origin differs from destination, plain `YYYY-MM-DD` dates, pickup not in the past, ETA after pickup and within 120 days), or move one manually (pick up, deliver, record POD, cancel, revise ETA). Invalid moves are rejected (HTTP 409). Every change is recorded with who did it and when.
- **Lane performance reporting:** import delivery history as CSV with row-level validation (bad rows are reported by line number and skipped, re-importing a reference is rejected), then SQL reports of on-time rate by lane, customer, week or service, a weekly trend, and a drill-down to the shipments behind any row. Exports: the aggregated Monday table as CSV, and a flat fact table (lane, week and on-time flag precomputed) for Power BI (Get Data > Text/CSV). Eight weeks of sample history are seeded so the report works before the first import; the Vancouver to Toronto lane runs late on purpose.
- **Accounts:** register, sign in, sign out, sign out everywhere, change password. Every data endpoint needs a signed-in user. Resetting the sample data is admin only.

## Run it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload      # open http://localhost:8000
pytest -q                          # run the 84 tests
```

On first run the app creates `edi-lane.db` in the current folder, seeds the tracked shipments and eight weeks of sample delivery history, and serves the page. Register an account in the browser to sign in; to make yourself an admin, start the server with `ELR_ADMINS=your-username` before registering that name (see Settings), or use the admin command line below.

`pytest -q` works from the project folder with the virtual environment activated. A `pytest.ini` puts the project root on the import path.

With Docker (runs as a non-root user, has a health check, data lives in the `elr-data` volume):

```bash
docker build -t edi-lane-reporting .
docker run -p 8000:8000 -v elr-data:/data \
  -e ELR_ALLOW_REGISTRATION=0 -e ELR_ALLOW_RESET=0 -e ELR_SEED=0 -e ELR_TZ=America/Toronto \
  --name elr edi-lane-reporting
docker exec -it elr python -m app.manage create-user boss --admin
```

## Settings

All settings are environment variables. `.env.example` lists the names only — set real values in your shell or a local `.env` that is never committed (`.gitignore` covers `.env`, databases and key files).

| Variable | Default | Meaning |
| --- | --- | --- |
| `ELR_DB` | `edi-lane.db` | Database file path |
| `ELR_ADMINS` | empty | Comma separated usernames that become admins **when they register** |
| `ELR_ALLOW_REGISTRATION` | `1` | Set `0` to close public sign-up; create accounts with `python -m app.manage` |
| `ELR_ALLOW_RESET` | `1` | Set `0` to disable "Reset demo data" for everyone, admins included |
| `ELR_SEED` | `1` | Set `0` to start with an empty database instead of the sample data |
| `ELR_TZ` | server timezone | Business timezone (for example `America/Toronto`). Decides what "today" means |
| `ELR_COOKIE_SECURE` | automatic | The session cookie is `Secure` over HTTPS. `1` or `0` forces it |
| `ELR_TRUST_PROXY` | `0` | `1` when behind a reverse proxy that sets `X-Forwarded-For` and `X-Forwarded-Proto`. Only then are they believed |
| `ELR_ALLOWED_ORIGINS` | empty | Extra host names allowed in the `Origin` header (only needed if your proxy changes the `Host` header) |
| `ELR_DOCS` | off | `1` turns on the `/docs` API pages. Off by default |

## Accounts and security

- **Passwords** are hashed with scrypt and a random salt (Python standard library). They are never stored or returned. Rules: 10 to 128 characters, not blank, at least 5 different characters, must not contain the username, not on a list of common passwords.
- **Sessions** use a random token in an `HttpOnly`, `SameSite=Lax` cookie (`Secure` over HTTPS). Only the SHA-256 of the token is stored. They expire after 8 hours, each login issues a new token, an account keeps at most 10 live sessions, and changing a password or "sign out everywhere" ends all other sessions. A blocked account's sessions stop working at once.
- **Login errors** are identical for a wrong password, an unknown user and a blocked account, and the unknown-user path does the same hashing work, so neither the message nor the timing reveals which usernames exist.
- **Brute force limits** (HTTP 429): 5 failures per username from one address locks that pair for 5 minutes, even with the right password; 30 failures from one address stops username spraying; 25 failures against one username from any addresses stops distributed guessing. Sign-ups are limited to 20 per 10 minutes per address and password changes to 5 wrong guesses. The counters live in memory with a size cap, so they reset on restart and are per process.
- **CSRF:** every non-GET request must send `X-Requested-With: XMLHttpRequest` (browsers do not let cross-site forms add it, and a cross-origin script needs a CORS preflight that is never granted). A request that carries an `Origin` header must also come from this site's own host.
- **Browser protections:** a Content-Security-Policy that allows only this site's own scripts and styles (the page has no inline script, style or event handler), plus `X-Frame-Options`, `nosniff`, `Referrer-Policy`, `Cache-Control: no-store` on API responses, and HSTS over HTTPS. All shipment text is HTML-escaped before it is shown.
- **Input limits:** request bodies over 32 KB are refused (1 MB for the EDI feed and CSV import, which are bulk inputs). All SQL uses parameters. CSV export neutralises cells that start with `=`, `+`, `-` or `@` so a spreadsheet will not run them as formulas.
- **Roles:** `analyst` (default) and `admin`. The admin command line (`python -m app.manage`) can create users, change roles, reset passwords, and block or unblock accounts. It refuses to demote or block the last active admin.
- **Using it for real:** close sign-up (`ELR_ALLOW_REGISTRATION=0`) and create people with the command line. With sign-up open, anyone who can reach the page can create an account and see every shipment, and whoever registers a name listed in `ELR_ADMINS` first becomes that admin.

## API

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/healthz` | Liveness check (no sign-in) |
| GET | `/api/config` | Whether sign-up and reset are on (no sign-in) |
| POST | `/api/auth/register`, `/login`, `/logout`, `/logout-all` | Create an account, sign in, sign out, sign out everywhere |
| POST | `/api/auth/password` | Change password (needs the current one) |
| GET | `/api/auth/me` | Current user |
| GET | `/api/shipments?include_cancelled=&limit=&offset=` | Tracked shipments EDI statuses apply to |
| GET | `/api/shipments/{ref}` | One tracked shipment with its history |
| POST | `/api/shipments` | Track a shipment (validated; `customer` is optional) |
| POST | `/api/shipments/{ref}/action` | `pick`, `done`, `pod` or `cancel` |
| PATCH | `/api/shipments/{ref}` | Revise the ETA |
| POST | `/api/reset` | Restore the sample data (admin only, can be turned off) |
| POST | `/api/edi/214` | Post a raw X12 214 interchange (`text/plain`); returns accepted / duplicate / rejected per status |
| GET | `/api/edi/messages` | Recent EDI messages and their outcomes |
| GET | `/api/edi/review?status=` | The review queue of rejected messages |
| POST | `/api/edi/review/{id}` | `{"action": "retry"}` or `{"action": "discard"}` a queued message |
| GET | `/api/edi/sample?ref=&code=` | A ready-to-post sample 214 for a shipment and status code |
| POST | `/api/reports/import` | Import delivery history CSV (`text/csv`); valid rows import, bad rows return line-numbered errors |
| GET | `/api/reports/lane-performance?group_by=lane\|customer\|week\|service&date_from=&date_to=&customer=&origin=&destination=&service=` | On-time report plus weekly trend |
| GET | `/api/reports/drilldown?group_by=&key=` | The delivered shipments behind one report row |
| GET | `/api/reports/lane-performance.csv?...` | The aggregated report as CSV |
| GET | `/api/reports/powerbi.csv?...` | Flat fact table for Power BI (Get Data > Text/CSV) |

Every error body looks like `{"detail": "message"}` or `{"detail": {"errors": {"field": "message"}}}`.

## Design notes

- This project was split out as its own standalone project (December 2026): the EDI feed and lane reporting originally grew inside another internal tool, and now live here with their own database, schema (version 1, tracked with `PRAGMA user_version`; a database from a newer version is refused), settings and tests. Nothing here imports that other tool — a packaging test guards that.
- The EDI feed is a documented subset of X12 214 (`app/edi214.py`), not a full implementation: one profile, known segments only, no 997 functional acknowledgements. Idempotency is keyed on sender + reference + status code + event time, so a carrier re-sending the same event in a new interchange cannot apply it twice. Rejected messages are kept verbatim in the review queue so retry applies exactly what was sent.
- Reporting history lives in its own table (`lane_shipments`), separate from the tracked shipments, so importing last quarter's deliveries does not flood the registry EDI statuses apply to. On time means delivered on or before the promised date; period filters apply to the delivery date; weeks start on Monday. The aggregates are SQL (`app/reports.py`), with group-by expressions from a fixed whitelist and every value bound as a parameter.
- Sample dates are generated relative to today so the demo always has current-looking data.

## Tests

84 tests, all run by `pytest -q`:

| File | Tests | Covers |
| --- | --- | --- |
| `test_edi214.py` | 39 | EDI parsing, envelope/segment validation, idempotency, review queue retry/discard |
| `test_reports.py` | 19 | CSV row validation, import idempotency, SQL aggregates, drill-down, exports |
| `test_api.py` | 10 | Auth gate, tracked-shipment registry, validation, workflow, reset, schema version |
| `test_packaging.py` | 9 | How the project is run: `pytest`, requirements, Docker, `.gitignore`, `.env.example`, no dependency on the other tool |
| `test_security.py` | 7 | Headers, CSRF/origin checks, body limits, password rules, login error shape |

## Not production ready

- No email verification, password reset by email, or multi-factor sign-in.
- The brute-force counters are in memory and per process, so run one worker or move them to a shared store.
- The body-size limit trusts the `Content-Length` header; put a proxy with its own limit in front.
- Sign-up reveals whether a username is taken.
- SQLite is single-server. A real deployment would use a hosted database such as SQL Server or Postgres, a migration tool such as Alembic, HTTPS, and backups.
- The EDI profile is simulated: a real carrier feed would need the trading-partner agreement's exact segment usage, 997 acknowledgements, and a transport (SFTP/AS2/VAN) in front of the parser.

## How AI tools were used

An AI assistant (working as a small architect/builder/reviewer team) built the EDI feed and lane reporting features with their tests, then extracted them into this standalone project at the owner's direction, adapting the tests and verifying both projects independently. The output was not taken on trust: the tests pass, and the limits above are written down rather than hidden.
