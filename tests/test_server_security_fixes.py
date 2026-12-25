"""Regression tests for the server security fixes (password changes and UTC timestamps).

Every scenario runs against a throw-away server database in a subprocess.
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PREAMBLE = """
import os, sys
os.environ["SERVER_DB_PATH"] = os.environ["DB"]
os.environ["APP_ENVIRONMENT"] = "production"
os.environ["ADMIN_USERNAME"] = "sec-admin"
os.environ["ADMIN_EMAIL"] = "sec-admin@example.com"
os.environ["ADMIN_PASSWORD"] = "Sec-Admin-Pass-1"
os.environ["ADMIN_TOTP_SECRET"] = "JBSWY3DPEHPK3PXP"
import server
from commitmaster.totp import totp_at
client = server.app.test_client()

def register(name, email, password="victim-password-1"):  # nosec - test credential fixture
    r = client.post("/api/auth/register", json={"username": name, "email": email,
                    "full_name": name, "password": password})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["user"]["id"], r.get_json()["token"]

def at(addr, **headers):
    return dict(environ_base={"REMOTE_ADDR": addr}, headers=headers)

def admin_login():
    r = client.post("/api/admin/login", json={"username_or_email": "sec-admin",
                    "password": "Sec-Admin-Pass-1", "totp_code": totp_at("JBSWY3DPEHPK3PXP")},
                    headers={"X-CommitMaster-Product": "admin"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["user"]["id"], {"Authorization": "Bearer " + r.get_json()["token"]}
"""


def _run(body: str, timeout: int = 90) -> None:
    with tempfile.TemporaryDirectory() as directory:
        env = os.environ.copy()
        env.update({"DB": os.path.join(directory, "sec.db"), "PYTHONPATH": ROOT})
        result = subprocess.run([sys.executable, "-c", PREAMBLE + textwrap.dedent(body)],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)
        if result.returncode != 0 or "ok" not in result.stdout:
            raise AssertionError(f"scenario failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr[-3000:]}")


class TestPasswordChange(unittest.TestCase):
    def test_08_current_password_is_mandatory_for_self_service(self):
        _run("""
            uid, token = register("victim", "victim@example.com", "victim-password-1")
            auth = {"Authorization": "Bearer " + token}
            url = "/api/users/%d/password" % uid
            r = client.post(url, json={"new_password": "attacker-password"}, headers=auth)
            assert r.status_code == 400, r.get_json()
            r = client.post(url, json={"new_password": "attacker-password", "current_password": "guess"}, headers=auth)
            assert r.status_code == 401, r.get_json()
            # The password was not changed by either attempt.
            login = client.post("/api/auth/login", json={"username_or_email": "victim", "password": "victim-password-1"})
            assert login.status_code == 200, login.get_json()
            fresh = {"Authorization": "Bearer " + login.get_json()["token"]}
            r = client.post(url, json={"new_password": "brand-new-pass", "current_password": "victim-password-1"}, headers=fresh)
            assert r.status_code == 200, r.get_json()
            # Old sessions die, new password works, old one does not.
            assert client.get("/api/users/%d/preferences" % uid, headers=fresh).status_code == 401
            assert client.post("/api/auth/login", json={"username_or_email": "victim", "password": "victim-password-1"}).status_code == 401
            assert client.post("/api/auth/login", json={"username_or_email": "victim", "password": "brand-new-pass"}).status_code == 200
            print("ok")
        """)

    def test_10_admin_self_change_needs_current_password_and_authenticator(self):
        _run("""
            admin_id, headers = admin_login()
            url = "/api/users/%d/password" % admin_id
            r = client.post(url, json={"new_password": "New-Admin-Pass-2"}, headers=headers)
            assert r.status_code == 400, r.get_json()
            r = client.post(url, json={"new_password": "New-Admin-Pass-2", "current_password": "Sec-Admin-Pass-1"}, headers=headers)
            assert r.status_code == 401, r.get_json()
            r = client.post(url, json={"new_password": "New-Admin-Pass-2", "current_password": "Sec-Admin-Pass-1",
                                       "totp_code": "000000"}, headers=headers)
            assert r.status_code == 401, r.get_json()
            r = client.post(url, json={"new_password": "New-Admin-Pass-2", "current_password": "Sec-Admin-Pass-1",
                                       "totp_code": totp_at("JBSWY3DPEHPK3PXP")}, headers=headers)
            assert r.status_code == 200, r.get_json()
            print("ok")
        """)

    def test_11_admin_can_still_reset_another_users_password(self):
        _run("""
            uid, _ = register("victim", "victim@example.com", "victim-password-1")
            _, headers = admin_login()
            r = client.post("/api/users/%d/password" % uid, json={"new_password": "reset-by-admin"}, headers=headers)
            assert r.status_code == 200, r.get_json()
            assert client.post("/api/auth/login", json={"username_or_email": "victim", "password": "reset-by-admin"}).status_code == 200
            audit = server.get_db().execute("SELECT action FROM audit_log WHERE action = 'password_reset_by_admin'").fetchall()
            assert audit, "admin reset was not audited"
            print("ok")
        """)


class TestAdminRoutes(unittest.TestCase):
    def test_disabling_ends_sessions_and_is_audited(self):
        _run("""
            _, headers = admin_login()
            for number, (method, path, off, on) in enumerate((
                    ("put", "/api/admin/users/%d", {"is_active": 0}, {"is_active": 1}),
                    ("post", "/api/admin/users/bulk-status", {"is_active": 0}, {"is_active": 1}))):
                uid, token = register("person%d" % number, "person%d@example.com" % number)
                auth = {"Authorization": "Bearer " + token}
                own = "/api/users/%d/preferences" % uid
                assert client.get(own, headers=auth).status_code == 200
                url = path % uid if "%" in path else path
                for body in (off, on):
                    r = getattr(client, method)(url, json={**body, "user_ids": [uid]}, headers=headers)
                    assert r.status_code == 200, r.get_json()
                    assert client.get(own, headers=auth).status_code == 401, "an old session came back to life"
            r = client.post("/api/settings", json={"key": "default_theme", "value": "x"}, headers=headers)
            assert r.status_code == 200, r.get_json()
            actions = {row["action"] for row in server.get_db().execute("SELECT action FROM audit_log")}
            assert {"enable_user", "disable_user", "change_setting"} <= actions, actions
            print("ok")
        """)

    def test_primary_administrator_cannot_be_disabled(self):
        _run("""
            admin_id, headers = admin_login()
            r = client.put("/api/admin/users/%d" % admin_id, json={"is_active": 0}, headers=headers)
            assert r.status_code == 400, r.get_json()
            assert client.get("/api/admin/users", headers=headers).status_code == 200
            print("ok")
        """)


CLIENT_PREAMBLE = """
import os
os.environ["COMMITMASTER_DATA_DIR"] = os.environ["DATA"]
os.environ.pop("COMMITMASTER_SERVER_URL", None)
from commitmaster import database as db
db.init_db()
uid = db.create_user("carol", "carol@example.com", "Carol", "old-password-1")
assert uid
def can_login(pw):
    # Checks the local hash directly, so it is unaffected by a mocked server URL.
    row = db.get_conn().execute("SELECT password_hash FROM users WHERE id = ?", (uid,)).fetchone()
    return db._verify_password(pw, row["password_hash"])
"""


def _run_client(body: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        env = os.environ.copy()
        env.update({"DATA": directory, "PYTHONPATH": ROOT})
        result = subprocess.run([sys.executable, "-c", CLIENT_PREAMBLE + textwrap.dedent(body)],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=90)
        if result.returncode != 0 or "ok" not in result.stdout:
            raise AssertionError(f"client scenario failed\nstdout:\n{result.stdout}\nstderr:\n{result.stderr[-3000:]}")


class TestClientPasswordChange(unittest.TestCase):
    def test_14_local_change_requires_the_current_password(self):
        _run_client("""
            ok, msg = db.change_password_ex(uid, "new-password-2")
            assert not ok and "Current password" in msg, (ok, msg)
            ok, msg = db.change_password_ex(uid, "new-password-2", current_password="wrong")
            assert not ok and "incorrect" in msg, (ok, msg)
            assert can_login("old-password-1") and not can_login("new-password-2")
            ok, msg = db.change_password_ex(uid, "new-password-2", current_password="old-password-1")
            assert ok, msg
            assert can_login("new-password-2") and not can_login("old-password-1")
            print("ok")
        """)

    def test_15_server_rejection_is_reported_and_nothing_changes_locally(self):
        _run_client("""
            class Resp:
                status_code = 401
                def json(self):
                    return {"error": "Current password is incorrect."}
            db.get_server_url = lambda: "http://server.invalid"
            db.requests.post = lambda *a, **k: Resp()
            ok, msg = db.change_password_ex(uid, "new-password-2", current_password="old-password-1")
            assert not ok and msg == "Current password is incorrect.", (ok, msg)
            assert can_login("old-password-1") and not can_login("new-password-2")
            print("ok")
        """)

    def test_16_server_success_is_mirrored_locally(self):
        _run_client("""
            sent = {}
            class Resp:
                status_code = 200
                def json(self):
                    return {"ok": True}
            def fake_post(url, json=None, **kw):
                sent.update(json or {})
                return Resp()
            db.get_server_url = lambda: "http://server.invalid"
            db.requests.post = fake_post
            ok, msg = db.change_password_ex(uid, "new-password-2", current_password="old-password-1", totp_code="123456")
            assert ok, msg
            assert sent == {"new_password": "new-password-2", "current_password": "old-password-1", "totp_code": "123456"}, sent
            db.get_server_url = lambda: ""
            assert can_login("new-password-2")
            print("ok")
        """)


class TestUtcTimestamps(unittest.TestCase):
    def test_12_session_expiry_uses_utc(self):
        _run("""
            from datetime import datetime
            conn = server.get_db()
            cur = conn.cursor()
            uid, _ = register("clock", "clock@example.com")
            tok, expires = server.insert_session(cur, uid, scope="user", hours=1)
            conn.commit()
            sqlite_now = datetime.strptime(conn.execute("SELECT datetime('now')").fetchone()[0], "%Y-%m-%d %H:%M:%S")
            delta = (datetime.strptime(expires, "%Y-%m-%d %H:%M:%S") - sqlite_now).total_seconds()
            assert 3500 < delta < 3700, delta   # exactly one hour ahead of SQLite's UTC clock, in any timezone
            print("ok")
        """)

    def test_13_utcnow_matches_sqlite_utc(self):
        _run("""
            from datetime import datetime
            conn = server.get_db()
            sqlite_now = datetime.strptime(conn.execute("SELECT datetime('now')").fetchone()[0], "%Y-%m-%d %H:%M:%S")
            assert abs((server._utcnow() - sqlite_now).total_seconds()) < 5
            print("ok")
        """)


if __name__ == "__main__":
    unittest.main()
