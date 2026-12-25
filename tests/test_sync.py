"""Cross-device sync: idempotent pushes, paged pulls, conflicts, isolation, offline queue, upgrades."""
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import requests

# Import the server against a throwaway database, never the developer's local one.
os.environ.setdefault("SERVER_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="cm-sync-import-"), "server.db"))
import server  # noqa: E402
from commitmaster import migrations, sync_client


def _ts(n):
    return f"2026-12-18T10:00:{n:02d}Z"


class ServerCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="cm-sync-")
        self.patch = mock.patch.object(server, "DB_FILE", os.path.join(self.dir, "server.db"))
        self.patch.start()
        server.init_db()
        server.run_migrations()
        self.client = server.app.test_client()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def make_user(self, name, password="Synthetic-Pass-1"):
        conn = server.get_db()
        cur = conn.cursor()
        cur.execute("INSERT INTO users (username, email, full_name, password_hash) VALUES (?, ?, ?, ?)",
                    (name, f"{name}@example.test", name, server.hash_password(password)))
        uid = cur.lastrowid
        cur.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (uid,))
        token, _ = server.insert_session(cur, uid)
        conn.commit()
        conn.close()
        return uid, {"Authorization": f"Bearer {token}"}

    def push(self, headers, changes, key="key-00000001", device="dev-a"):
        return self.client.post("/api/sync/push", headers=headers,
                                json={"idempotency_key": key, "device_id": device, "changes": changes})

    def pull(self, headers, since=0, limit=500):
        return self.client.get(f"/api/sync/pull?since={since}&limit={limit}", headers=headers).get_json()


class TestServerSync(ServerCase):
    def test_push_then_pull_on_another_device(self):
        _, h = self.make_user("alice")
        r = self.push(h, [{"kind": "preference", "record_id": "theme", "updated_at": _ts(1),
                           "payload": {"value": "light"}}])
        self.assertEqual(r.status_code, 200)
        page = self.pull(h)
        self.assertEqual([c["record_id"] for c in page["changes"]], ["theme"])
        self.assertFalse(page["has_more"])

    def test_pagination(self):
        _, h = self.make_user("bob")
        changes = [{"kind": "commit", "record_id": f"c{i}", "updated_at": _ts(i),
                    "payload": {"repo_name": "r", "message": f"feat: {i}"}} for i in range(5)]
        self.push(h, changes)
        first = self.pull(h, limit=2)
        self.assertTrue(first["has_more"])
        rest = self.pull(h, since=first["next"], limit=10)
        self.assertEqual(len(first["changes"]) + len(rest["changes"]), 5)

    def test_retry_with_same_key_is_applied_once(self):
        uid, h = self.make_user("carol")
        change = [{"kind": "commit", "record_id": "c1", "updated_at": _ts(1), "payload": {"message": "fix: x"}}]
        a = self.push(h, change, key="retry-key-1").get_json()
        b = self.push(h, change, key="retry-key-1").get_json()
        self.assertEqual(a, b)
        conn = server.get_db()
        n = conn.execute("SELECT COUNT(*) FROM commit_activity WHERE user_id = ?", (uid,)).fetchone()[0]
        conn.close()
        self.assertEqual(n, 1)

    def test_last_writer_wins_per_preference(self):
        _, h = self.make_user("dave")
        self.push(h, [{"kind": "preference", "record_id": "theme", "updated_at": _ts(5),
                       "payload": {"value": "dark"}}], key="k-newer-1", device="dev-a")
        r = self.push(h, [{"kind": "preference", "record_id": "theme", "updated_at": _ts(3),
                           "payload": {"value": "light"}}], key="k-older-1", device="dev-b").get_json()
        self.assertEqual(r["skipped"], ["theme"])
        self.assertEqual(self.pull(h)["changes"][0]["payload"]["value"], "dark")

    def test_commits_are_append_only(self):
        _, h = self.make_user("erin")
        c = {"kind": "commit", "record_id": "same", "updated_at": _ts(1), "payload": {"message": "a"}}
        self.push(h, [c], key="k-commit-1")
        later = dict(c, updated_at=_ts(9), payload={"message": "rewritten"})
        r = self.push(h, [later], key="k-commit-2").get_json()
        self.assertEqual(r["skipped"], ["same"])

    def test_secrets_are_refused(self):
        _, h = self.make_user("frank")
        for change in ({"kind": "preference", "record_id": "openai_api_key", "updated_at": _ts(1),
                        "payload": {"value": "x"}},
                       {"kind": "commit", "record_id": "c1", "updated_at": _ts(1),
                        "payload": {"message": "m", "api_key": "x"}},
                       {"kind": "finding", "record_id": "f1", "updated_at": _ts(1),
                        "payload": {"evidence": {"diff": "+x"}}}):
            self.assertEqual(self.push(h, [change], key="k-secret-" + change["record_id"]).status_code, 400)

    def test_accounts_are_isolated(self):
        _, ha = self.make_user("gina")
        _, hb = self.make_user("hank")
        self.push(ha, [{"kind": "commit", "record_id": "private", "updated_at": _ts(1), "payload": {"message": "m"}}])
        self.assertEqual(self.pull(hb)["changes"], [])
        self.assertEqual(self.client.get("/api/sync/pull").status_code, 401)

    def test_export_and_delete(self):
        uid, h = self.make_user("ivy", password="Synthetic-Pass-2")
        self.push(h, [{"kind": "commit", "record_id": "c1", "updated_at": _ts(1), "payload": {"message": "m"}}])
        export = self.client.get("/api/account/export", headers=h).get_json()
        self.assertNotIn("password_hash", export["user"])
        self.assertEqual(len(export["synced_records"]), 1)
        self.assertEqual(self.client.delete("/api/account", headers=h, json={"password": "wrong"}).status_code, 403)
        self.assertEqual(self.client.delete("/api/account", headers=h,
                                            json={"password": "Synthetic-Pass-2"}).status_code, 200)
        conn = server.get_db()
        left = conn.execute("SELECT COUNT(*) FROM sync_records WHERE user_id = ?", (uid,)).fetchone()[0]
        conn.close()
        self.assertEqual(left, 0)


class _Resp:
    def __init__(self, r):
        self.status_code, self._json, self.text = r.status_code, r.get_json(), r.get_data(as_text=True)

    def json(self):
        return self._json


def _local_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE user_preferences (user_id INTEGER PRIMARY KEY, theme TEXT, accent_color TEXT)")
    conn.execute("CREATE TABLE commit_activity (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, "
                 "repo_path TEXT, repo_name TEXT, commit_hash TEXT, commit_msg TEXT, files_count INTEGER, "
                 "status TEXT, committed_at TEXT DEFAULT CURRENT_TIMESTAMP)")
    conn.commit()
    migrations.migrate(conn, sync_client.DESKTOP_MIGRATIONS)
    return conn


class TestClientSync(ServerCase):
    def setUp(self):
        super().setUp()
        self.uid, h = self.make_user("jules")
        self.token = h["Authorization"].split()[1]
        self.offline = False

        def fake_request(method, url, headers=None, json=None, params=None, timeout=None):
            if self.offline:
                raise requests.ConnectionError("offline")
            path = url.split("://", 1)[1].split("/", 1)[1]
            if method == "POST":
                return _Resp(self.client.post("/" + path, headers=headers, json=json))
            return _Resp(self.client.get("/" + path, headers=headers, query_string=params))

        self.req = mock.patch.object(sync_client.requests, "request", side_effect=fake_request)
        self.req.start()
        self.sleep = mock.patch.object(sync_client.time, "sleep")
        self.sleep.start()
        self.a = _local_db(os.path.join(self.dir, "a.db"))
        self.b = _local_db(os.path.join(self.dir, "b.db"))

    def tearDown(self):
        self.a.close()
        self.b.close()
        self.req.stop()
        self.sleep.stop()
        super().tearDown()

    def sync(self, conn):
        return sync_client.sync_now(conn, self.uid, "http://sync.test", self.token)

    def test_two_devices_converge(self):
        sync_client.enqueue(self.a, self.uid, "preference", "theme", {"value": "light"})
        sync_client.enqueue(self.a, self.uid, "commit", "abc123", {"repo_name": "app", "message": "feat: x"})
        self.assertEqual(self.sync(self.a)["pushed"], 2)
        result = self.sync(self.b)
        self.assertEqual(result["pulled"], 2)
        self.assertEqual(self.b.execute("SELECT theme FROM user_preferences WHERE user_id = ?",
                                        (self.uid,)).fetchone()[0], "light")
        self.assertEqual(self.b.execute("SELECT commit_msg, repo_path FROM commit_activity").fetchone(),
                         ("feat: x", ""))
        self.assertEqual(self.sync(self.b)["pulled"], 0)          # incremental: nothing new

    def test_offline_changes_wait_in_the_outbox(self):
        sync_client.enqueue(self.a, self.uid, "preference", "accent_color", {"value": "#ff0000"})
        self.offline = True
        result = self.sync(self.a)
        self.assertIn("offline", result["error"])
        self.assertEqual(sync_client.pending_count(self.a, self.uid), 1)
        self.offline = False
        self.assertEqual(self.sync(self.a)["pushed"], 1)
        self.assertEqual(sync_client.pending_count(self.a, self.uid), 0)

    def test_secrets_never_enter_the_outbox(self):
        self.assertFalse(sync_client.enqueue(self.a, self.uid, "preference", "openai_api_key", {"value": "x"}))
        self.assertFalse(sync_client.enqueue(self.a, self.uid, "preference", "projects_dirs", {"value": "C:/x"}))
        self.assertEqual(sync_client.pending_count(self.a, self.uid), 0)

    def test_newer_local_edit_beats_older_remote(self):
        sync_client.enqueue(self.a, self.uid, "preference", "theme", {"value": "light"}, updated_at=_ts(9))
        sync_client._apply_remote(self.a, self.uid, {"kind": "preference", "record_id": "theme",
                                                     "updated_at": _ts(1), "payload": {"value": "dark"}})
        self.assertIsNone(self.a.execute("SELECT theme FROM user_preferences").fetchone())


class TestMigrations(unittest.TestCase):
    def test_upgrade_keeps_existing_rows_and_runs_once(self):
        d = tempfile.mkdtemp(prefix="cm-mig-")
        try:
            conn = sqlite3.connect(os.path.join(d, "old.db"))
            conn.execute("CREATE TABLE user_preferences (user_id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE commit_activity (id INTEGER PRIMARY KEY, user_id INTEGER, repo_path TEXT, "
                         "repo_name TEXT, commit_hash TEXT, commit_msg TEXT, files_count INTEGER, status TEXT, "
                         "committed_at TEXT)")
            conn.execute("INSERT INTO commit_activity (user_id, commit_msg) VALUES (1, 'old work')")
            conn.commit()
            self.assertEqual(migrations.migrate(conn, sync_client.DESKTOP_MIGRATIONS), [2])
            self.assertEqual(migrations.migrate(conn, sync_client.DESKTOP_MIGRATIONS), [])
            self.assertEqual(conn.execute("SELECT commit_msg, sync_id FROM commit_activity").fetchone(),
                             ("old work", None))
            conn.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_versions_must_ascend(self):
        bad = [migrations.Migration(3, "b", lambda c: None), migrations.Migration(2, "a", lambda c: None)]
        with self.assertRaises(ValueError):
            migrations.migrate(sqlite3.connect(":memory:"), bad)


if __name__ == "__main__":
    unittest.main()
