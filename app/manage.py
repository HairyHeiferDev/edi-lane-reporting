"""Admin commands, run on the server:  python -m app.manage <command>

Use these when sign-up is closed (ELR_ALLOW_REGISTRATION=0) or to fix an account.
Passwords are always typed at a hidden prompt, never put on the command line.
"""
import argparse
import getpass
import sqlite3
import sys

from . import main as core


def ask_password(getpw) -> str:
    first = getpw("New password: ")
    if first != getpw("Repeat password: "):
        raise SystemExit("The passwords do not match.")
    return first


def run(argv=None, getpw=getpass.getpass) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.manage", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user", help="create an account")
    c.add_argument("username")
    c.add_argument("--admin", action="store_true", help="give the admin role")
    sub.add_parser("list-users", help="show all accounts")
    r = sub.add_parser("set-role", help="change an account's role")
    r.add_argument("username")
    r.add_argument("role", choices=["analyst", "admin"])
    for name, help_ in (("reset-password", "set a new password and sign the user out everywhere"),
                        ("deactivate", "block an account and end its sessions"),
                        ("activate", "unblock an account")):
        sub.add_parser(name, help=help_).add_argument("username")
    args = parser.parse_args(argv)

    core.init_db()
    username = getattr(args, "username", "").strip().lower()

    def fail(msg: str) -> int:
        print(msg, file=sys.stderr)
        return 1

    with core.db() as conn:
        if args.cmd == "list-users":
            for u in conn.execute("SELECT username, role, active, created FROM users ORDER BY id"):
                print(f"{u['username']:<30} {u['role']:<11} {'active' if u['active'] else 'blocked':<8} {u['created']}")
            return 0
        if args.cmd == "create-user":
            errors = core.check_username(username)
            if errors:
                return fail(errors["username"])
            pw = ask_password(getpw)
            errors = core.check_password(pw, username)
            if errors:
                return fail(errors["password"])
            try:
                conn.execute("INSERT INTO users(username, pw_hash, role, created) VALUES (?,?,?,?)",
                             (username, core.hash_password(pw), "admin" if args.admin else "analyst",
                              core.today().isoformat()))
            except sqlite3.IntegrityError:
                return fail("That username is taken.")
            print(f"Created {username}.")
            return 0

        row = conn.execute("SELECT id, role, active FROM users WHERE username=?", (username,)).fetchone()
        if row is None:
            return fail(f"No user named {username!r}.")
        if args.cmd == "set-role":
            if row["role"] == "admin" and args.role != "admin" and conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0] <= 1:
                return fail("That is the only active admin. Make another admin first.")
            conn.execute("UPDATE users SET role=? WHERE id=?", (args.role, row["id"]))
        elif args.cmd == "reset-password":
            pw = ask_password(getpw)
            errors = core.check_password(pw, username)
            if errors:
                return fail(errors["password"])
            conn.execute("UPDATE users SET pw_hash=? WHERE id=?", (core.hash_password(pw), row["id"]))
            conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
        elif args.cmd == "deactivate":
            if row["role"] == "admin" and conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0] <= 1:
                return fail("That is the only active admin. Make another admin first.")
            conn.execute("UPDATE users SET active=0 WHERE id=?", (row["id"],))
            conn.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
        elif args.cmd == "activate":
            conn.execute("UPDATE users SET active=1 WHERE id=?", (row["id"],))
        print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
