"""CommitMaster admin terminal: manage accounts from a command window.

This is a separate program from the desktop app. It is never packaged with the app, the app
cannot open it, and it has its own credentials that are not a CommitMaster account.

    python admin_terminal.py                      manage the accounts on this computer
    python admin_terminal.py --server https://... manage the accounts on your cloud server
    python admin_terminal.py --setup              change this computer's admin credentials

On first use on this computer you choose an admin name and password. Nothing is built in. Only a
salted scrypt hash is stored (admin_terminal.json in the data folder). With --server, the server
checks its own administrator password and authenticator code. A session is never saved: closing
the window, "logout", or ten idle minutes ends it.

What the local password does and does not do: it keeps the terminal closed to someone who sits
down at your unlocked PC. It cannot stop a person or program that already runs as your Windows
user, because that user owns the database file itself.
"""
from __future__ import annotations

import argparse
import cmd
import getpass
import hashlib
import hmac
import json
import os
import secrets
import shlex
import sys
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

MIN_PASSWORD = 12
MAX_FAILURES = 5
LOCK_SECONDS = 15 * 60
IDLE_SECONDS = 10 * 60
_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024, "dklen": 32}
SETTINGS = ("default_theme", "default_accent", "default_font_family", "default_pattern",
            "smtp_host", "smtp_port", "smtp_user", "smtp_pass")
SECRET_SETTINGS = ("smtp_pass",)


class AdminError(RuntimeError):
    """A refusal or failure to show to the administrator as it is."""


def clean(value: Any, width: int = 0) -> str:
    """Text from the database, safe to print: names and commit messages are other people's input."""
    text = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in str(value if value is not None else ""))
    return text[: width - 1] + "…" if width and len(text) > width else text


# ── credentials for this computer ─────────────────────────────────────────────

class Credentials:
    """The admin name and scrypt hash for this computer, with a lock after repeated failures."""

    def __init__(self, path: str) -> None:
        self.path = path

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def _load(self) -> Dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not all(isinstance(data.get(k), str) and data[k] for k in ("name", "salt", "hash")):
                raise ValueError("missing fields")
            return data
        except (OSError, ValueError) as exc:
            # Never treat a damaged file as "not set up yet": that would let anyone reset it.
            raise AdminError(f"The admin credentials file cannot be read ({type(exc).__name__}): {self.path}") from exc

    def _save(self, data: Dict[str, Any]) -> None:
        temp = self.path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        try:
            os.chmod(temp, 0o600)
        except OSError:
            pass
        os.replace(temp, self.path)

    @staticmethod
    def _hash(password: str, salt: str) -> str:
        return hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt), **_SCRYPT).hex()

    def set(self, name: str, password: str) -> None:
        name = name.strip()
        if len(name) < 3:
            raise AdminError("The admin name needs at least 3 characters.")
        if len(password) < MIN_PASSWORD:
            raise AdminError(f"The admin password needs at least {MIN_PASSWORD} characters.")
        if name.lower() in password.lower():
            raise AdminError("The password must not contain the admin name.")
        salt = secrets.token_hex(16)
        self._save({"name": name, "salt": salt, "hash": self._hash(password, salt), "failures": 0, "locked_until": 0})

    def is_starter(self) -> bool:
        """True while a simple login written for the owner has not been replaced through set()."""
        return bool(self._load().get("starter"))

    def check(self, name: str, password: str) -> bool:
        data = self._load()
        wait = float(data.get("locked_until") or 0) - time.time()
        if wait > 0:
            raise AdminError(f"Too many wrong attempts. Try again in {int(wait // 60) + 1} minute(s).")
        good_password = hmac.compare_digest(self._hash(password, data["salt"]), data["hash"])
        good_name = hmac.compare_digest(name.strip().lower().encode(), data["name"].lower().encode())
        if good_password and good_name:
            if data.get("failures"):
                self._save({**data, "failures": 0, "locked_until": 0})
            return True
        failures = int(data.get("failures") or 0) + 1
        locked = failures >= MAX_FAILURES
        self._save({**data, "failures": 0 if locked else failures,
                    "locked_until": time.time() + LOCK_SECONDS if locked else 0})
        return False


# ── the accounts on this computer ─────────────────────────────────────────────

class LocalAccounts:
    """Works directly on the desktop app's database. Never contacts a server."""

    label = "this computer"

    def __init__(self) -> None:
        from commitmaster import database, paths
        self.db = database
        database.init_db()
        self.conn = database.get_conn()
        self.audit_path = os.path.join(paths.get_data_dir(), "admin_terminal_audit.jsonl")

    def _rows(self, sql: str, args: tuple = ()) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def audit(self, action: str, detail: str = "") -> None:
        with open(self.audit_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                     "action": action, "detail": detail}) + "\n")

    def users(self) -> List[Dict[str, Any]]:
        return self._rows("""
            SELECT id, username, email, full_name, is_active, created_at, last_login, deletion_scheduled_until,
                   (SELECT COUNT(*) FROM commit_activity WHERE user_id = users.id) AS total_commits
            FROM users ORDER BY id""")

    def stats(self) -> Dict[str, Any]:
        one = lambda sql: self.conn.execute(sql).fetchone()[0]     # noqa: E731
        return {
            "Accounts": one("SELECT COUNT(*) FROM users"),
            "Enabled accounts": one("SELECT COUNT(*) FROM users WHERE is_active = 1"),
            "Commits recorded": one("SELECT COUNT(*) FROM commit_activity"),
            "Commits in the last 7 days": one(
                "SELECT COUNT(*) FROM commit_activity WHERE committed_at >= datetime('now', '-7 days')"),
        }

    def activity(self, limit: int) -> List[Dict[str, Any]]:
        return self._rows("""
            SELECT ca.committed_at, u.username, ca.repo_name, ca.commit_msg FROM commit_activity ca
            JOIN users u ON u.id = ca.user_id ORDER BY ca.committed_at DESC, ca.id DESC LIMIT ?""", (limit,))

    def security(self, limit: int) -> List[Dict[str, Any]]:
        return self._rows("""
            SELECT e.created_at, u.username, e.repo_name, e.security, e.errors FROM app_events e
            LEFT JOIN users u ON u.id = e.user_id
            WHERE e.kind = 'scan' AND (e.security > 0 OR e.errors > 0)
            ORDER BY e.created_at DESC LIMIT ?""", (limit,))

    def set_active(self, user_id: int, active: bool) -> None:
        # Enabling also cancels a pending deletion, or the account would still expire.
        self.conn.execute(
            "UPDATE users SET is_active = ?" + (", deleted_at = NULL, deletion_scheduled_until = NULL" if active else "")
            + " WHERE id = ?", (int(active), user_id))
        self.sign_out(user_id)

    def sign_out(self, user_id: int) -> None:
        self.conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        self.conn.commit()

    def delete(self, user_id: int) -> None:
        self.db.hard_delete_user(user_id)
        from commitmaster import account_manager
        account_manager.remove_saved_account(user_id)

    def reset_password(self, user_id: int, password: str) -> None:
        self.db._apply_local_password(user_id, password)

    def settings(self) -> Dict[str, str]:
        return {r["key"]: r["value"] for r in self._rows("SELECT key, value FROM system_settings")}

    def set_setting(self, key: str, value: str) -> None:
        if key in SECRET_SETTINGS and value:
            value = self.db._encrypt_token(value)
        self.conn.execute(
            "INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at", (key, value))
        self.conn.commit()

    def close(self) -> None:
        self.db.close_conn()


# ── the accounts on a cloud server ────────────────────────────────────────────

class ServerAccounts:
    """The server's admin API. The server checks every request; the session stays in memory."""

    def __init__(self, url: str) -> None:
        import requests
        parts = urlparse(url.strip().rstrip("/"))
        host = parts.hostname or ""
        if parts.scheme != "https" and not (parts.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")):
            raise AdminError("Use an https:// address, so the admin password is never sent unencrypted.")
        if not host or parts.username or parts.password:
            raise AdminError("That is not a usable server address.")
        self.http = requests.Session()
        self.http.headers["X-CommitMaster-Product"] = "admin"
        self.errors = requests.RequestException
        self.url, self.label = parts.geturl(), host

    def _call(self, method: str, path: str, **kw) -> Dict[str, Any]:
        try:
            # A redirect could carry the session to another host, so none is followed.
            response = self.http.request(method, self.url + path, timeout=20, allow_redirects=False, **kw)
        except self.errors as exc:
            raise AdminError(f"The server could not be reached ({type(exc).__name__}).") from exc
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200:
            raise AdminError(clean((body or {}).get("error") or f"The server answered HTTP {response.status_code}.", 300))
        return body if isinstance(body, dict) else {}

    def sign_in(self, name: str, password: str, code: str) -> None:
        body = self._call("POST", "/api/admin/login",
                          json={"username_or_email": name, "password": password, "totp_code": code})
        if body.get("scope") != "admin" or not body.get("token"):
            raise AdminError("The server did not issue an administrator session.")
        self.http.headers["Authorization"] = f"Bearer {body['token']}"

    def audit(self, action: str, detail: str = "") -> None:
        """The server writes its own audit log."""

    def users(self) -> List[Dict[str, Any]]:
        return self._call("GET", "/api/admin/users").get("users") or []

    def stats(self) -> Dict[str, Any]:
        raw = self._call("GET", "/api/admin/stats").get("stats") or {}
        return {k.replace("_", " ").capitalize(): v for k, v in raw.items() if not isinstance(v, (list, dict))}

    def activity(self, limit: int) -> List[Dict[str, Any]]:
        return self._call("GET", "/api/activity/commits", params={"limit": limit}).get("activity") or []

    def security(self, limit: int) -> List[Dict[str, Any]]:
        return self._call("GET", "/api/events/security", params={"limit": limit}).get("events") or []

    def set_active(self, user_id: int, active: bool) -> None:
        self._call("PUT", f"/api/admin/users/{user_id}", json={"is_active": int(active)})

    def sign_out(self, user_id: int) -> None:
        raise AdminError("The server has no separate sign-out. Reset the password or disable the account instead.")

    def delete(self, user_id: int) -> None:
        self._call("DELETE", f"/api/admin/users/{user_id}", params={"hard": "true"})

    def reset_password(self, user_id: int, password: str) -> None:
        self._call("POST", f"/api/users/{user_id}/password", json={"new_password": password})

    def settings(self) -> Dict[str, str]:
        return self._call("GET", "/api/settings").get("settings") or {}

    def set_setting(self, key: str, value: str) -> None:
        self._call("POST", "/api/settings", json={"key": key, "value": value})

    def close(self) -> None:
        self.http.headers.pop("Authorization", None)
        self.http.close()


# ── the terminal ──────────────────────────────────────────────────────────────

class AdminShell(cmd.Cmd):
    prompt = "admin> "
    doc_header = "Commands (type 'help <command>' for one of them)"

    def __init__(self, accounts, *, reauthenticate: Callable[[], bool], ask: Callable[[str], str] = input,
                 ask_hidden: Callable[[str], str] = getpass.getpass,
                 change_login: Optional[Callable[[], None]] = None, **kw) -> None:
        super().__init__(**kw)
        self.change_login = change_login
        self.accounts, self.reauthenticate = accounts, reauthenticate
        self.ask, self.ask_hidden = ask, ask_hidden
        self.last_used = time.monotonic()
        self.intro = f"Managing accounts on {accounts.label}. Type 'help' for the commands, 'logout' to leave."

    # -- plumbing --
    def say(self, text: str = "") -> None:
        self.stdout.write(text + "\n")

    def table(self, headers: List[str], rows: List[List[Any]], empty: str) -> None:
        if not rows:
            return self.say(empty)
        cells = [[clean(c, 48) for c in row] for row in rows]
        widths = [max(len(h), *(len(r[i]) for r in cells)) for i, h in enumerate(headers)]
        for row in [headers, ["-" * w for w in widths], *cells]:
            self.say("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())

    def onecmd(self, line: str) -> bool:
        if time.monotonic() - self.last_used > IDLE_SECONDS and line.strip() not in ("logout", "exit", "EOF"):
            self.say("You have been away for a while. Sign in again to continue.")
            try:
                if not self.reauthenticate():
                    self.say("Not signed in. Goodbye.")
                    return True
            except AdminError as exc:
                self.say(str(exc))
                return True
        try:
            return bool(super().onecmd(line))
        except AdminError as exc:
            self.say(str(exc))
        except (EOFError, KeyboardInterrupt):
            self.say("\nCancelled. Nothing was changed.")
        finally:
            self.last_used = time.monotonic()
        return False

    def emptyline(self) -> bool:
        return False

    def default(self, line: str) -> Optional[bool]:
        if line == "EOF":
            return True
        self.say("Unknown command. Type 'help' for the list.")
        return None

    def _user(self, arg: str) -> Dict[str, Any]:
        """The account named by an id or an exact username."""
        name = arg.strip().strip('"')
        if not name:
            raise AdminError("Say which account: its id or its exact username.")
        users = self.accounts.users()
        found = [u for u in users if str(u["username"]).lower() == name.lower()] or \
                [u for u in users if str(u["id"]) == name]
        if not found:
            raise AdminError("No account has that id or username. Type 'users' for the list.")
        return found[0]

    def _count(self, arg: str) -> int:
        try:
            return max(1, min(500, int(arg or 20)))
        except ValueError:
            raise AdminError("Give a number, for example: activity 50") from None

    def _done(self, action: str, user: Dict[str, Any], message: str) -> None:
        self.accounts.audit(action, f"account id {user['id']}")
        self.say(message)

    # -- commands --
    def do_users(self, arg: str) -> None:
        """users [text]: list the accounts, or only those whose name or email contains the text."""
        text = arg.strip().lower()
        rows = [[u["id"], u["username"], u.get("email") or "", "enabled" if u.get("is_active") else "disabled",
                 u.get("total_commits") or 0, u.get("last_login") or "never"]
                for u in self.accounts.users()
                if text in f"{u['username']} {u.get('email') or ''} {u.get('full_name') or ''}".lower()]
        self.table(["Id", "Username", "Email", "Status", "Commits", "Last sign-in"], rows, "No accounts match.")

    def do_stats(self, _arg: str) -> None:
        """stats: totals for accounts and commits."""
        for name, value in self.accounts.stats().items():
            self.say(f"{name}: {clean(value)}")

    def do_activity(self, arg: str) -> None:
        """activity [number]: the latest commits recorded, 20 unless you say otherwise."""
        rows = [[a.get("committed_at"), a.get("username"), a.get("repo_name"), a.get("commit_msg")]
                for a in self.accounts.activity(self._count(arg))]
        self.table(["When (UTC)", "Account", "Repository", "Message"], rows, "No commits recorded.")

    def do_security(self, arg: str) -> None:
        """security [number]: the latest scans that found security problems or errors."""
        rows = [[e.get("created_at"), e.get("username"), e.get("repo_name"), e.get("security"), e.get("errors")]
                for e in self.accounts.security(self._count(arg))]
        self.table(["When (UTC)", "Account", "Repository", "Security", "Errors"], rows, "Nothing found so far.")

    def do_enable(self, arg: str) -> None:
        """enable <id or username>: let the account sign in again, and cancel a scheduled deletion."""
        user = self._user(arg)
        self.accounts.set_active(user["id"], True)
        self._done("enable", user, f"{clean(user['username'])} can sign in again.")

    def do_disable(self, arg: str) -> None:
        """disable <id or username>: block the account from signing in. Its data is kept."""
        user = self._user(arg)
        self.accounts.set_active(user["id"], False)
        self._done("disable", user, f"{clean(user['username'])} is disabled. Its data is kept; 'enable' undoes this.")

    def do_signout(self, arg: str) -> None:
        """signout <id or username>: end the account's saved sessions, so it needs its password again."""
        user = self._user(arg)
        self.accounts.sign_out(user["id"])
        self._done("signout", user, f"{clean(user['username'])} has to sign in again.")

    def do_password(self, arg: str) -> None:
        """password <id or username>: set a new password for the account."""
        user = self._user(arg)
        first = self.ask_hidden(f"New password for {clean(user['username'])}: ")
        if len(first) < 8:
            raise AdminError("Use at least 8 characters. Nothing was changed.")
        if first != self.ask_hidden("The same password again: "):
            raise AdminError("The two passwords differ. Nothing was changed.")
        self.accounts.reset_password(user["id"], first)
        self._done("password", user, "Password changed. The account has to sign in again.")

    def do_delete(self, arg: str) -> None:
        """delete <id or username>: permanently delete the account and its CommitMaster data."""
        user = self._user(arg)
        name = clean(user["username"])
        self.say(f"This permanently deletes {name}: the account, settings, saved GitHub accounts and commit history "
                 "in CommitMaster.\nIt cannot be undone. Repositories and files on disk are not touched.")
        if self.ask("Type the username to confirm: ").strip() != name:
            raise AdminError("The name did not match. Nothing was deleted.")
        self.accounts.delete(user["id"])
        self._done("delete", user, f"{name} was deleted.")

    def do_settings(self, _arg: str) -> None:
        """settings: show the settings that apply to every account."""
        have = self.accounts.settings()
        self.table(["Setting", "Value"], [[k, "(saved, hidden)" if k in SECRET_SETTINGS and have.get(k)
                                           else have.get(k) or "(not set)"] for k in SETTINGS], "")
        if self.change_login:
            self.say("\nTo change your own admin name or password, type: login")

    def do_login(self, _arg: str) -> None:
        """login: change the admin name and password of this terminal."""
        if not self.change_login:
            raise AdminError("A cloud server's admin login is set on the server itself, not here.")
        self.change_login()
        self.accounts.audit("login-changed")

    def do_set(self, arg: str) -> None:
        """set <setting> <value>: change one setting. For smtp_pass leave the value out; you are asked for it."""
        try:
            words = shlex.split(arg)
        except ValueError:
            raise AdminError("Close the quotation mark and try again.") from None
        if not words or words[0] not in SETTINGS:
            raise AdminError("Choose one of: " + ", ".join(SETTINGS))
        key, value = words[0], " ".join(words[1:])
        if key in SECRET_SETTINGS:
            if value:
                raise AdminError(f"Do not type it on the command line. Enter just: set {key}")
            value = self.ask_hidden(f"{key} (hidden, empty to clear): ")
        elif key == "smtp_port" and not (value.isdigit() and 0 < int(value) < 65536):
            raise AdminError("The port is a number from 1 to 65535.")
        self.accounts.set_setting(key, value)
        self.accounts.audit("setting", key)
        self.say(f"{key} saved.")

    def do_logout(self, _arg: str) -> bool:
        """logout: end the session and close the terminal."""
        return True

    do_exit = do_logout


# ── sign-in and start ─────────────────────────────────────────────────────────

def _same_as_app_account(name: str, password: str) -> bool:
    """True when these would double as a CommitMaster account's sign-in."""
    from commitmaster import database as db
    db.init_db()
    for row in db.get_conn().execute("SELECT username, email, password_hash FROM users LIMIT 200"):
        if name.strip().lower() in (row["username"].lower(), (row["email"] or "").lower()):
            return True
        if db._verify_password(password, row["password_hash"]):
            return True
    return False


def set_up(credentials: Credentials, ask=input, ask_hidden=getpass.getpass, say=print) -> None:
    if credentials.exists():
        say("Changing the admin credentials needs the current ones.")
        if not credentials.check(ask("Current admin name: "), ask_hidden("Current admin password: ")):
            raise AdminError("Those details are not right. Nothing was changed.")
    say(f"Choose an admin name and a password of at least {MIN_PASSWORD} characters. "
        "They must differ from every CommitMaster account.")
    name, password = ask("Admin name: "), ask_hidden("Admin password: ")
    if password != ask_hidden("The same password again: "):
        raise AdminError("The two passwords differ. Nothing was saved.")
    if _same_as_app_account(name, password):
        raise AdminError("That name or password already belongs to a CommitMaster account. Choose different ones.")
    credentials.set(name, password)
    say("Admin credentials saved. Keep them somewhere safe: they cannot be shown again.")


def open_accounts(server: str, credentials: Credentials, ask=input, ask_hidden=getpass.getpass, say=print):
    """Sign in. Returns (accounts, reauthenticate)."""
    if server:
        accounts = ServerAccounts(server)

        def sign_in() -> bool:
            accounts.sign_in(ask("Server admin name: "), ask_hidden("Password: "), ask("Authenticator code: ").strip())
            return True

        sign_in()
        return accounts, sign_in

    if not credentials.exists():
        say("No admin credentials exist on this computer yet.")
        set_up(credentials, ask, ask_hidden, say)

    def check() -> bool:
        for _attempt in range(3):
            if credentials.check(ask("Admin name: "), ask_hidden("Admin password: ")):
                return True
            say("Those details are not right.")
        return False

    if not check():
        raise AdminError("Not signed in.")
    accounts = LocalAccounts()
    accounts.audit("sign-in")
    if credentials.is_starter():
        say("You are using an easy starter password. Type 'login' to choose your own.")
    return accounts, check


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="admin_terminal.py", description="Manage CommitMaster accounts.")
    parser.add_argument("--server", default="", metavar="URL", help="manage a cloud server instead of this computer")
    parser.add_argument("--setup", action="store_true", help="set or change this computer's admin credentials")
    parser.add_argument("--data-dir", default="", metavar="FOLDER", help="use another CommitMaster data folder")
    options = parser.parse_args(argv)
    if options.data_dir:
        if not os.path.isdir(options.data_dir):
            print("That data folder does not exist.")
            return 1
        os.environ["COMMITMASTER_DATA_DIR"] = options.data_dir

    from commitmaster import paths
    credentials = Credentials(os.path.join(paths.get_data_dir(), "admin_terminal.json"))
    try:
        if options.setup:
            set_up(credentials)
            return 0
        accounts, reauthenticate = open_accounts(options.server, credentials)
    except AdminError as exc:
        print(exc)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 1
    try:
        AdminShell(accounts, reauthenticate=reauthenticate,
                   change_login=None if options.server else lambda: set_up(credentials)).cmdloop()
    except KeyboardInterrupt:
        pass
    finally:
        accounts.close()
    print("Signed out.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
