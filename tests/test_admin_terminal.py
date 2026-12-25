"""The admin terminal: its own credentials, real effects on accounts, and nothing in the app."""
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import admin_terminal as at

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME, PASSWORD = "terminal-owner", "a long synthetic phrase 42"


def scripted(*answers):
    waiting = list(answers)
    return lambda _prompt="": waiting.pop(0)


class TestCredentials(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.credentials = at.Credentials(os.path.join(folder.name, "admin_terminal.json"))

    def test_only_a_salted_hash_is_stored(self):
        self.credentials.set(NAME, PASSWORD)
        with open(self.credentials.path, encoding="utf-8") as handle:
            self.assertNotIn(PASSWORD, handle.read())
        self.assertTrue(self.credentials.check(NAME.upper(), PASSWORD))
        self.assertFalse(self.credentials.check(NAME, "wrong"))
        self.assertFalse(self.credentials.check("someone", PASSWORD))

    def test_weak_choices_are_refused(self):
        for name, password in (("ab", PASSWORD), (NAME, "short"), (NAME, NAME + "-and-more")):
            with self.assertRaises(at.AdminError):
                self.credentials.set(name, password)
        self.assertFalse(self.credentials.exists())

    def test_five_wrong_attempts_lock_even_the_right_password(self):
        self.credentials.set(NAME, PASSWORD)
        for _ in range(at.MAX_FAILURES):
            self.assertFalse(self.credentials.check(NAME, "wrong"))
        with self.assertRaisesRegex(at.AdminError, "Too many"):
            self.credentials.check(NAME, PASSWORD)
        with mock.patch.object(at.time, "time", return_value=time.time() + at.LOCK_SECONDS + 1):
            self.assertTrue(self.credentials.check(NAME, PASSWORD))

    def test_a_damaged_file_never_opens_setup_again(self):
        with open(self.credentials.path, "w", encoding="utf-8") as handle:
            handle.write("{}")
        with self.assertRaisesRegex(at.AdminError, "cannot be read"):
            at.open_accounts("", self.credentials, scripted("x"), scripted("y"), lambda *_: None)

    def test_changing_credentials_needs_the_current_ones(self):
        self.credentials.set(NAME, PASSWORD)
        with self.assertRaises(at.AdminError):
            at.set_up(self.credentials, scripted(NAME), scripted("wrong"), lambda *_: None)
        self.assertTrue(self.credentials.check(NAME, PASSWORD))


class TestServerAddress(unittest.TestCase):
    def test_admin_password_is_never_sent_unencrypted_or_to_odd_addresses(self):
        for url in ("http://example.com", "ftp://example.com", "example.com", "https://u:p@example.com", ""):
            with self.assertRaises(at.AdminError):
                at.ServerAccounts(url)
        at.ServerAccounts("https://example.com/")
        at.ServerAccounts("http://localhost:5000")


def run_isolated(body, **env):
    """Run a scenario in its own process with an empty data folder."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        merged = {**os.environ, "PYTHONPATH": ROOT, "COMMITMASTER_DATA_DIR": folder,
                  "SERVER_DB_PATH": os.path.join(folder, "server.db"), **env}
        merged.pop("COMMITMASTER_SERVER_URL", None)
        result = subprocess.run([sys.executable, "-c", PREAMBLE + textwrap.dedent(body)], cwd=ROOT, env=merged,
                                capture_output=True, text=True, encoding="utf-8", timeout=90)
        if result.returncode or "all good" not in result.stdout:
            raise AssertionError(result.stdout + result.stderr[-3000:])


PREAMBLE = """
import io, os
import admin_terminal as at
from commitmaster import database as db
def scripted(*answers):
    waiting = list(answers)
    return lambda _p="": waiting.pop(0)
def shell(accounts, *hidden, typed=()):
    out = io.StringIO()
    s = at.AdminShell(accounts, reauthenticate=lambda: False, ask=scripted(*typed), ask_hidden=scripted(*hidden), stdout=out)
    def run(line):
        out.seek(0); out.truncate(0)
        s.stopped = s.onecmd(line)
        return out.getvalue()
    run.shell = s
    return run
"""


class TestLocalAccounts(unittest.TestCase):
    def test_manage_accounts_on_this_computer(self):
        run_isolated("""
            db.init_db()
            ann = db.create_user("ann", "ann@example.com", "Ann", "ann-password-1")
            bob = db.create_user("bob\\x1b[2J", "bob@example.com", "Bob", "bob-password-1")
            db.log_commit(ann, "C:/x", "feat: one")
            token = db.create_session_token(ann)
            run = shell(at.LocalAccounts(), "new-password-9", "new-password-9", typed=("wrong", "ann"))
            listed = run("users")
            assert "ann@example.com" in listed and "bob@example.com" in listed and "\\x1b" not in listed, listed
            assert "bob" not in run("users ann")
            assert "Accounts: 2" in run("stats") and "feat: one" in run("activity 5")
            assert "disabled" in run("disable ann")
            assert db.validate_session_token(token) is None and db.authenticate("ann", "ann-password-1") is None
            run("enable ann")
            assert db.authenticate("ann", "ann-password-1")
            assert "changed" in run("password ann")
            assert db.authenticate("ann", "new-password-9") and not db.authenticate("ann", "ann-password-1")
            assert "Nothing was deleted" in run("delete ann")
            assert "was deleted" in run("delete ann") and "No account" in run("delete ann")
            assert "command line" in run("set smtp_pass visible") and "Choose one of" in run("set role admin")
            run("set default_theme dark")
            assert db.get_system_setting("default_theme") == "dark"
            log = open(run.shell.accounts.audit_path, encoding="utf-8").read()
            assert '"delete"' in log and "new-password-9" not in log
            print("all good")
        """)

    def test_mail_password_is_encrypted_and_hidden_but_still_usable(self):
        run_isolated("""
            run = shell(at.LocalAccounts(), "synthetic-mail-pass")
            run("set smtp_pass")
            stored = db.get_system_setting("smtp_pass")
            assert "synthetic" not in stored and db._decrypt_token(stored) == "synthetic-mail-pass"
            shown = run("settings")
            assert "saved, hidden" in shown and "synthetic" not in shown
            print("all good")
        """)

    def test_credentials_must_differ_from_app_accounts(self):
        run_isolated("""
            db.init_db()
            db.create_user("ann", "ann@example.com", "Ann", "ann-long-password-1")
            path = os.path.join(os.environ["COMMITMASTER_DATA_DIR"], "c.json")
            for name, pw in (("ann", "something else entirely"), ("ann@example.com", "something else entirely"),
                             ("owner", "ann-long-password-1")):
                try:
                    at.set_up(at.Credentials(path), scripted(name), scripted(pw, pw), lambda *_: None)
                except at.AdminError as exc:
                    assert "already belongs" in str(exc)
                else:
                    raise SystemExit("accepted")
            accounts, _check = at.open_accounts("", at.Credentials(path), scripted("owner", "owner"),
                                                scripted(*["a different phrase 7"] * 3), lambda *_: None)
            assert accounts.users()[0]["username"] == "ann"
            print("all good")
        """)

    def test_login_command_replaces_a_starter_login(self):
        run_isolated("""
            path = os.path.join(os.environ["COMMITMASTER_DATA_DIR"], "c.json")
            c = at.Credentials(path)
            c.set("starter-name", "first synthetic phrase")
            c._save({**c._load(), "starter": True})
            said = []
            accounts, _check = at.open_accounts("", c, scripted("starter-name"), scripted("first synthetic phrase"), said.append)
            assert c.is_starter() and "starter password" in said[-1], said
            out = io.StringIO()
            s = at.AdminShell(accounts, reauthenticate=lambda: False, stdout=out, change_login=lambda: at.set_up(
                c, scripted("starter-name", "owner"), scripted("first synthetic phrase", *["second synthetic one"] * 2), said.append))
            s.onecmd("settings"); assert "type: login" in out.getvalue()
            s.onecmd("login")
            assert c.check("owner", "second synthetic one") and not c.is_starter()
            print("all good")
        """)

    def test_username_can_be_changed_only_with_the_password(self):
        run_isolated("""
            from commitmaster import account_manager
            db.init_db()
            ann = db.create_user("ann", "ann@example.com", "Ann", "ann-password-1")
            db.create_user("bob", "bob@example.com", "Bob", "bob-password-1")
            account_manager.save_account(dict(db.get_user(ann)), "")
            for name, pw in (("annie", "wrong"), ("annie", ""), ("BOB", "ann-password-1"),
                             ("bob@example.com", "ann-password-1"), ("a b c", "ann-password-1"), ("x", "ann-password-1")):
                assert not db.change_username(ann, name, pw)[0], name
            assert db.change_username(ann, "annie", "ann-password-1") == (True, "")
            account_manager.rename_saved_account(ann, "annie")
            assert "annie" in open(account_manager.paths.get_accounts_path(), encoding="utf-8").read()
            assert db.authenticate("annie", "ann-password-1") and not db.authenticate("ann", "ann-password-1")
            print("all good")
        """)

    def test_idle_session_asks_again_before_running_anything(self):
        shell = at.AdminShell(mock.Mock(label="x"), reauthenticate=lambda: False, stdout=io.StringIO())
        shell.last_used -= at.IDLE_SECONDS + 1
        self.assertTrue(shell.onecmd("delete 1"))
        shell.accounts.delete.assert_not_called()


class TestServerAccounts(unittest.TestCase):
    def test_manage_accounts_on_a_server_with_password_and_code(self):
        run_isolated("""
            import threading
            from werkzeug.serving import make_server
            from commitmaster.totp import totp_at
            import server
            live = make_server("127.0.0.1", 0, server.app, threaded=True)
            threading.Thread(target=live.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{live.server_port}"
            made = server.app.test_client().post("/api/auth/register", json={
                "username": "member", "email": "m@example.com", "full_name": "M", "password": "member-password-1"})
            assert made.status_code == 201, made.get_json()
            try:
                at.ServerAccounts(url).sign_in("member", "member-password-1", "000000")
            except at.AdminError:
                pass
            else:
                raise SystemExit("a standard account signed in")
            accounts = at.ServerAccounts(url)
            accounts.sign_in(os.environ["ADMIN_USERNAME"], os.environ["ADMIN_PASSWORD"], totp_at(os.environ["ADMIN_TOTP_SECRET"]))
            run = shell(accounts, "changed-password-2", "changed-password-2", typed=("member",))
            assert "member" in run("users") and "commits" in run("stats").lower()
            assert "disabled" in run("disable member")
            login = lambda pw: server.app.test_client().post(
                "/api/auth/login", json={"username_or_email": "member", "password": pw}).status_code
            assert login("member-password-1") != 200
            run("enable member"); assert login("member-password-1") == 200
            assert "changed" in run("password member"); assert login("changed-password-2") == 200
            for line in ("activity", "security", "settings", "set default_theme dark"):
                assert "HTTP" not in run(line), line
            assert "was deleted" in run("delete member"); assert login("changed-password-2") != 200
            actions = {r[0] for r in server.get_db().execute("SELECT action FROM audit_log")}
            assert {"admin_login", "disable_user", "enable_user", "delete_user"} <= actions, actions
            live.shutdown()
            print("all good")
        """)


class TestAppHasNoAdministrator(unittest.TestCase):
    def test_app_and_package_do_not_contain_the_terminal(self):
        for folder, _dirs, names in os.walk(os.path.join(ROOT, "commitmaster")):
            for name in names:
                if name.endswith(".py"):
                    with open(os.path.join(folder, name), encoding="utf-8") as handle:
                        self.assertNotIn("import admin_terminal", handle.read(), name)
        from package_layout.stage_packages import USER_EXCLUDED_FILES
        self.assertIn("admin_terminal.py", USER_EXCLUDED_FILES)
        with open(os.path.join(ROOT, "build_exe.py"), encoding="utf-8") as handle:
            self.assertIn('"--exclude-module", "admin_terminal"', handle.read())


if __name__ == "__main__":
    unittest.main()
