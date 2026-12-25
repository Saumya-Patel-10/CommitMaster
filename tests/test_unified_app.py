"""The desktop app has no administrator, and never stores a server administrator's session."""
import os
import re
import unittest

import app
from commitmaster import account_manager
from commitmaster import database as db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestAdminNeverStoredOnDevice(unittest.TestCase):
    def setUp(self):
        account_manager.remove_all_saved_accounts()
        # What a server administrator looks like after signing in to the standard workspace.
        uid = db.create_user("server.admin", "server.admin@example.com", "Server admin", "synthetic-pass-1") \
            or db.get_user_by_username_or_email("server.admin")["id"]
        db.get_conn().execute("UPDATE users SET role = 'admin' WHERE id = ?", (uid,))
        db.get_conn().commit()
        self.admin = db.get_user(uid)

    def tearDown(self):
        account_manager.remove_all_saved_accounts()
        db.hard_delete_user(self.admin["id"])
        db.set_active_session_token("")

    def test_save_account_skips_administrator(self):
        account_manager.save_account(dict(self.admin), "admin-token")
        self.assertEqual(account_manager.get_saved_accounts(), [])
        self.assertIsNone(account_manager.get_active_account_id())

    def test_sign_in_shows_a_standard_workspace_and_saves_nothing(self):
        app._clear_token()
        shown = app._start_session({**self.admin, "token": "t", "password_hash": "h", "github_token": "g"})
        self.assertEqual(shown["role"], "user")
        self.assertFalse({"token", "password_hash", "github_token"} & set(shown))
        self.assertEqual(account_manager.get_saved_accounts(), [])
        self.assertEqual(app._load_token(), "")

    def test_forget_removes_legacy_admin_entries(self):
        # Simulate a file left by an older build that listed the admin for quick sign-in.
        account_manager._write_data({"active_user_id": self.admin["id"], "accounts": [{
            "id": self.admin["id"], "username": self.admin["username"], "email": self.admin["email"],
            "role": "admin", "token": "old-token"}]})
        account_manager.forget_privileged_sessions()
        data = account_manager._read_data()
        self.assertEqual(data["accounts"], [])
        self.assertIsNone(data["active_user_id"])

    def test_quick_switch_never_opens_admin(self):
        account_manager._write_data({"active_user_id": None, "accounts": [{
            "id": self.admin["id"], "username": self.admin["username"], "role": "admin",
            "token": db.create_session_token(self.admin["id"])}]})
        self.assertIsNone(account_manager.switch_account(self.admin["id"]))


class TestNoBuiltInAdministrator(unittest.TestCase):
    SOURCES = ["app.py"] + [os.path.join("commitmaster", n)
                            for n in os.listdir(os.path.join(ROOT, "commitmaster")) if n.endswith(".py")]

    def test_database_never_seeds_an_administrator(self):
        self.assertFalse(hasattr(db, "_ensure_default_admin"))
        self.assertFalse(hasattr(db, "_get_admin_initial_password"))

    def test_no_real_email_addresses_in_app_source(self):
        email = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}")
        allowed = ("example.com", "users.noreply.github.com", "git@github.com")
        hits = []
        for rel in self.SOURCES:
            with open(os.path.join(ROOT, rel), encoding="utf-8") as handle:
                for match in email.finditer(handle.read()):
                    if not match.group(0).lower().endswith(allowed):
                        hits.append(f"{rel}: {match.group(0)}")
        self.assertEqual(hits, [])

    def test_retired_entry_points_are_gone(self):
        for name in ("admin_app.py", "commitmaster/admin_console.py", "commitmaster/admin_portal.py",
                     "scripts/grant_admin.py", "demo_app.py", "Launch_Admin_App.bat", "Launch_Demo_App.vbs"):
            self.assertFalse(os.path.exists(os.path.join(ROOT, name)), name)


if __name__ == "__main__":
    unittest.main()
