"""
Regression tests for the Store build that opened straight into the administrator account.

Older builds kept the admin console's data in the same folder as the public user app
(%LOCALAPPDATA%\\CommitMaster). That folder kept a valid admin session token, an
.admin_session file and an "active account" pointer to the admin. The user app resumed
that session on every launch. These tests rebuild that state with synthetic data in a
temporary folder and check that the user app now shows the sign-in screen instead.

Each check runs in a fresh subprocess because the product lock is process-wide.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Rebuilds the leftover state an older shared-folder build left behind.
_SEED_LEFTOVER_ADMIN = (
    "import json, app\n"
    "from commitmaster import database as db, account_manager as am, paths\n"
    "db.init_db()\n"
    # A database from before the change that removed the in-app administrator.
    "db.get_conn().execute('DELETE FROM schema_migrations WHERE version >= 3')\n"
    "uid = db.create_user('owner','owner@example.com','Owner','Owner-pass-123')\n"
    "db.get_conn().execute(\"UPDATE users SET role='admin' WHERE id=?\", (uid,)); db.get_conn().commit()\n"
    "tok = db.create_session_token(uid)\n"
    # Older builds wrote the admin into the quick sign-in list; current builds refuse to.
    "am._write_data({'active_user_id': uid, 'accounts': [dict(db.get_user(uid), token=tok)]})\n"
    "app._save_token(tok)\n"
    "json.dump({'token': tok}, open(paths.get_admin_token_path(), 'w'))\n"
)


def _run(code: str, data_dir: str) -> str:
    env = dict(os.environ)
    env["COMMITMASTER_DATA_DIR"] = data_dir
    env["PYTHONPATH"] = ROOT
    env.pop("COMMITMASTER_SERVER_URL", None)
    res = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT,
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return "\n".join(l for l in res.stdout.splitlines() if " [INFO" not in l and " [WARNING" not in l).strip()


class TestLeftoverAdminSession(unittest.TestCase):
    def test_user_app_does_not_resume_a_leftover_admin_session(self):
        with tempfile.TemporaryDirectory() as d:
            _run(_SEED_LEFTOVER_ADMIN, d)
            out = _run("import app\nprint(app._resume_saved_session())", d)
            self.assertEqual(out, "None")

    def test_startup_purge_removes_admin_tokens_and_entry(self):
        with tempfile.TemporaryDirectory() as d:
            _run(_SEED_LEFTOVER_ADMIN, d)
            out = _run(
                "import os, app\n"
                "from commitmaster import database as db, account_manager as am, paths\n"
                "print(am.forget_privileged_sessions() > 0)\n"
                "print(os.path.exists(paths.get_admin_token_path()))\n"
                "db.init_db()\n"
                "accs = am.get_saved_accounts()\n"
                "print(len(accs), am.get_active_account_id())\n"
                "print(db.get_conn().execute('SELECT COUNT(*) FROM sessions').fetchone()[0])\n"
                "print(app._resume_saved_session())\n"
                "owner = db.authenticate('owner', 'Owner-pass-123')\n"
                "print(owner['role'], db.get_conn().execute(\"SELECT COUNT(*) FROM users WHERE role='admin'\").fetchone()[0])",
                d)
            self.assertEqual(out.splitlines(), ["True", "False", "0 None", "0", "None", "user 0"])

    def test_admin_account_cannot_be_quick_switched_without_password(self):
        with tempfile.TemporaryDirectory() as d:
            _run(_SEED_LEFTOVER_ADMIN, d)
            out = _run(
                "from commitmaster import database as db, account_manager as am\n"
                "db.init_db()\n"
                "acc = am._read_data()['accounts'][0]\n"
                "print(am.switch_account(acc['id']))",
                d)
            self.assertEqual(out, "None")

    def test_regular_user_session_still_resumes(self):
        with tempfile.TemporaryDirectory() as d:
            out = _run(
                "import app\n"
                "from commitmaster import database as db, account_manager as am\n"
                "db.init_db()\n"
                "uid = db.create_user('dana','dana@example.com','Dana','Dana-pass-123')\n"
                "tok = db.create_session_token(uid)\n"
                "am.save_account(dict(db.get_user(uid)), tok); app._save_token(tok)\n"
                "am.forget_privileged_sessions()\n"
                "print(app._resume_saved_session()['username'])",
                d)
            self.assertEqual(out, "dana")

    def test_no_guessing_another_accounts_token(self):
        # With no token of its own, the app must not borrow the newest session row,
        # which can belong to any account on the PC.
        with tempfile.TemporaryDirectory() as d:
            out = _run(
                "from commitmaster import database as db\n"
                "db.init_db()\n"
                "uid = db.create_user('erin','erin@example.com','Erin','Erin-pass-123')\n"
                "db._save_local_session('tok-of-erin', uid)\n"
                "db.set_active_session_token('')\n"
                "print(repr(db.get_active_session_token()))",
                d)
            self.assertEqual(out, "''")


if __name__ == "__main__":
    unittest.main()
