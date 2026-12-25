"""Regression tests for the onboarding-report security fixes (issues 1-7).

1. /api/auth/update-password re-authenticates (current password; authenticator for admin).
2. Unattended auto-commit applies the secret checks (sensitive files excluded, secrets block).
3. Stored secrets use AES-256-GCM; legacy XOR ``enc:`` and plaintext values are migrated.
4. The Docker image contains every ``commitmaster`` module that server.py imports.
5. .gitignore covers the authenticator secret, key files and rotated logs.
6. A DATABASE_URL that would be ignored is reported loudly.
"""
import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from tests.test_server_security_fixes import ROOT, _run, _run_client

from commitmaster import secret_box
from commitmaster.secret_box import SecretBox


def _legacy_xor(value: str, material: str) -> str:
    """Reproduce what builds before AES-GCM wrote, to prove old data still reads."""
    key = hashlib.sha256(material.encode()).digest()
    data = bytes(b ^ key[i % len(key)] for i, b in enumerate(value.encode()))
    return "enc:" + base64.b64encode(data).decode()


_LEGACY_XOR_SRC = """
import base64 as _b64, hashlib as _hl
def _legacy_xor(value, material):
    key = _hl.sha256(material.encode()).digest()
    data = bytes(b ^ key[i % len(key)] for i, b in enumerate(value.encode()))
    return "enc:" + _b64.b64encode(data).decode()
"""


# ── 1. password change re-authentication ────────────────────────────────────────

class TestLegacyPasswordEndpoint(unittest.TestCase):
    def test_bearer_token_alone_cannot_change_a_password(self):
        _run("""
            uid, token = register("victim", "victim@example.com", "victim-password-1")
            other_id, _ = register("other", "other@example.com", "other-password-1")
            auth = {"Authorization": "Bearer " + token}
            url = "/api/auth/update-password"
            assert client.post(url, json={"user_id": uid, "new_password": "attacker-pw"}).status_code == 401
            r = client.post(url, json={"user_id": uid, "new_password": "attacker-pw"}, headers=auth)
            assert r.status_code == 400, r.get_json()
            r = client.post(url, json={"user_id": uid, "new_password": "attacker-pw",
                                       "current_password": "wrong"}, headers=auth)
            assert r.status_code == 401, r.get_json()
            # A wrong current password ends the session; sign in again to continue.
            login = client.post("/api/auth/login", json={"username_or_email": "victim",
                                "password": "victim-password-1"})
            assert login.status_code == 200, login.get_json()
            auth = {"Authorization": "Bearer " + login.get_json()["token"]}
            r = client.post(url, json={"user_id": other_id, "new_password": "attacker-pw",
                                       "current_password": "victim-password-1"}, headers=auth)
            assert r.status_code == 403, r.get_json()
            r = client.post(url, json={"user_id": "x", "new_password": "attacker-pw"}, headers=auth)
            assert r.status_code == 400, r.get_json()
            r = client.post(url, json={"user_id": uid, "new_password": "brand-new-pass",
                                       "current_password": "victim-password-1"}, headers=auth)
            assert r.status_code == 200, r.get_json()
            assert client.post("/api/auth/login", json={"username_or_email": "victim",
                               "password": "brand-new-pass"}).status_code == 200
            print("ok")
        """)

    def test_admin_account_also_needs_the_authenticator_code(self):
        _run("""
            admin_id, headers = admin_login()
            url = "/api/auth/update-password"
            body = {"user_id": admin_id, "new_password": "New-Admin-Pass-2",
                    "current_password": "Sec-Admin-Pass-1"}
            r = client.post(url, json=body, headers=headers)
            assert r.status_code == 401, r.get_json()
            r = client.post(url, json=dict(body, totp_code="000000"), headers=headers)
            assert r.status_code == 401, r.get_json()
            r = client.post(url, json=dict(body, totp_code=totp_at("JBSWY3DPEHPK3PXP")), headers=headers)
            assert r.status_code == 200, r.get_json()
            print("ok")
        """)

    def test_client_recovery_helper_never_calls_the_server(self):
        _run_client("""
            calls = []
            db.get_server_url = lambda: "http://server.invalid"
            db.requests.post = lambda *a, **k: calls.append(a) or None
            ok, msg = db.update_user_password(uid, "recovered-pass-9")
            assert ok, msg
            assert calls == [], calls
            assert can_login("recovered-pass-9")
            print("ok")
        """)


# ── 2. unattended commits share the secret checks ───────────────────────────────

def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


class TestUnattendedCommitScreen(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_sensitive_files_are_excluded_and_secrets_block(self):
        from commitmaster import commit_engine
        fake_token = "ghp_" + "A1b2C3d4E5" * 3 + "F6g7H8"        # synthetic, built at runtime
        self._write("app.py", "print('hello')\n")
        self._write(".env", "DEBUG=1\n")
        self._write("id_ed25519", "not really a key\n")
        self._write("config.py", f"TOKEN = '{fake_token}'\n")
        changes = [("??", "app.py"), ("??", ".env"), ("??", "id_ed25519"), ("??", "config.py")]
        screen = commit_engine.screen_unattended_commit(self.repo, changes, [".env", ".key"])
        self.assertIn(".env", screen["excluded"])
        self.assertIn("id_ed25519", screen["excluded"])
        self.assertIn("config.py", screen["blocking"])
        committed = [p for files in screen["groups"].values() for p in files]
        self.assertNotIn(".env", committed)
        self.assertNotIn("id_ed25519", committed)

    def test_clean_changes_pass_through(self):
        from commitmaster import commit_engine
        self._write("app.py", "print('hello')\n")
        self._write(".env", "DEBUG=1\n")
        screen = commit_engine.screen_unattended_commit(
            self.repo, [("??", "app.py"), ("??", ".env")], [".env"])
        self.assertEqual(screen["blocking"], {})
        self.assertEqual([p for f in screen["groups"].values() for p in f], ["app.py"])

    def test_inspection_failure_blocks_everything(self):
        from commitmaster import commit_engine, file_inspector
        self._write("app.py", "print('hello')\n")
        with mock.patch.object(file_inspector, "inspect_files", side_effect=RuntimeError("boom")):
            screen = commit_engine.screen_unattended_commit(self.repo, [("??", "app.py")], [])
        self.assertEqual(screen["groups"], {})
        self.assertIn("app.py", screen["blocking"])

    def test_no_unattended_path_builds_groups_without_patterns(self):
        for rel in ("commitmaster/user_dashboard.py",):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as handle:
                source = handle.read()
            self.assertNotIn("sensitive_patterns=[]", source, rel)
            self.assertIn("screen_unattended_commit", source, rel)


# ── 3. AES-256-GCM at rest ──────────────────────────────────────────────────────

class TestSecretBox(unittest.TestCase):
    def setUp(self):
        self.box = SecretBox(os.urandom(32), legacy_material="legacy-material")

    def test_round_trip_and_random_nonce(self):
        a, b = self.box.encrypt("ghp_example"), self.box.encrypt("ghp_example")
        self.assertTrue(a.startswith(secret_box.PREFIX))
        self.assertNotEqual(a, b)
        self.assertNotIn("ghp_example", a)
        self.assertEqual(self.box.decrypt(a), "ghp_example")
        self.assertEqual(self.box.encrypt(a), a)            # already current: unchanged

    def test_tampering_and_wrong_key_fail_closed(self):
        token = self.box.encrypt("sk-secret-value")
        raw = bytearray(base64.urlsafe_b64decode(token[len(secret_box.PREFIX):]))
        raw[-1] ^= 1
        tampered = secret_box.PREFIX + base64.urlsafe_b64encode(bytes(raw)).decode()
        self.assertEqual(self.box.decrypt(tampered), "")
        self.assertEqual(SecretBox(os.urandom(32)).decrypt(token), "")
        self.assertEqual(self.box.decrypt(secret_box.PREFIX + "!!notbase64"), "")

    def test_legacy_values_read_and_migrate(self):
        legacy = _legacy_xor("ghp_legacy_token", "legacy-material")
        self.assertEqual(self.box.decrypt(legacy), "ghp_legacy_token")
        migrated = self.box.migrate(legacy)
        self.assertTrue(migrated.startswith(secret_box.PREFIX))
        self.assertEqual(self.box.decrypt(migrated), "ghp_legacy_token")
        plain = self.box.migrate("plaintext-key")
        self.assertEqual(self.box.decrypt(plain), "plaintext-key")
        self.assertIsNone(self.box.migrate(migrated))
        self.assertIsNone(self.box.migrate("sk-...abcd"))
        self.assertIsNone(self.box.migrate(""))

    def test_key_file_is_created_once_and_reused(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"CM_TEST_KEY": ""}):
            path = os.path.join(directory, "sub", ".secret_key")
            first = SecretBox.from_env_or_file("CM_TEST_KEY", path)
            token = first.encrypt("value")
            second = SecretBox.from_env_or_file("CM_TEST_KEY", path)
            self.assertEqual(second.decrypt(token), "value")
            with open(path, "rb") as handle:
                self.assertEqual(len(base64.urlsafe_b64decode(handle.read().strip())), 32)

    def test_env_key_takes_precedence(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.dict(os.environ, {"CM_TEST_KEY": "a long operator supplied key"}):
            path = os.path.join(directory, ".secret_key")
            token = SecretBox.from_env_or_file("CM_TEST_KEY", path).encrypt("value")
            self.assertFalse(os.path.exists(path))
            self.assertEqual(SecretBox.from_env_or_file("CM_TEST_KEY", path).decrypt(token), "value")

    def test_desktop_database_migrates_legacy_tokens(self):
        _run_client(_LEGACY_XOR_SRC + textwrap.dedent("""
            acc_id = db.add_github_account(uid, "Work", "octo", "ghp_placeholder")
            legacy = _legacy_xor("ghp_old_xor_token", db._legacy_key_material())
            conn = db.get_conn()
            conn.execute("UPDATE github_accounts SET github_token = ? WHERE id = ?", (legacy, acc_id))
            conn.execute("UPDATE user_preferences SET openai_api_key = ? WHERE user_id = ?", ("sk-plain-old", uid))
            conn.commit()
            assert db.migrate_encrypted_secrets() == 2
            stored = conn.execute("SELECT github_token FROM github_accounts WHERE id = ?", (acc_id,)).fetchone()[0]
            assert stored.startswith("aesgcm1:") and "ghp_old" not in stored, stored
            key = conn.execute("SELECT openai_api_key FROM user_preferences WHERE user_id = ?", (uid,)).fetchone()[0]
            assert key.startswith("aesgcm1:"), key
            assert db.get_github_account(acc_id)["github_token"] == "ghp_old_xor_token"
            assert db.migrate_encrypted_secrets() == 0
            new_id = db.add_github_account(uid, "Home", "octo2", "ghp_brand_new")
            raw = conn.execute("SELECT github_token FROM github_accounts WHERE id = ?", (new_id,)).fetchone()[0]
            assert raw.startswith("aesgcm1:"), raw
            assert os.path.exists(os.path.join(os.path.dirname(db.DB_PATH), ".secret_key"))
            print("ok")
        """))

    def test_server_migrates_legacy_api_keys(self):
        _run(_LEGACY_XOR_SRC + textwrap.dedent("""
            uid, token = register("keyuser", "keyuser@example.com")
            legacy_material = os.getenv("SERVER_ENCRYPTION_KEY") or (server.DEFAULT_ADMIN_USER + ":cm_server_sec_key")
            conn = server.get_db()
            conn.execute("UPDATE user_preferences SET claude_api_key = ? WHERE user_id = ?",
                         (_legacy_xor("sk-ant-legacy-value-1234", legacy_material), uid))
            conn.commit()
            cur = conn.cursor()
            assert server.migrate_encrypted_secrets(cur) == 1
            conn.commit()
            stored = conn.execute("SELECT claude_api_key FROM user_preferences WHERE user_id = ?", (uid,)).fetchone()[0]
            assert stored.startswith("aesgcm1:"), stored
            prefs = client.get("/api/users/%d/preferences" % uid,
                               headers={"Authorization": "Bearer " + token}).get_json()["preferences"]
            assert prefs["claude_api_key"] == "sk-...1234", prefs["claude_api_key"]
            r = client.put("/api/users/%d/preferences" % uid, json={"openai_api_key": "sk-new-value-5678"},
                           headers={"Authorization": "Bearer " + token})
            assert r.status_code == 200
            raw = conn.execute("SELECT openai_api_key FROM user_preferences WHERE user_id = ?", (uid,)).fetchone()[0]
            assert raw.startswith("aesgcm1:"), raw
            print("ok")
        """))


# ── 4-6. packaging and deployment configuration ─────────────────────────────────

class TestDeploymentConfig(unittest.TestCase):
    def _read(self, rel):
        with open(os.path.join(ROOT, rel), encoding="utf-8") as handle:
            return handle.read()

    def test_docker_image_copies_every_module_server_imports(self):
        source = self._read("server.py")
        modules = set(re.findall(r"from commitmaster\.(\w+) import", source))
        modules |= set(re.findall(r"from commitmaster import (\w+)", source))
        self.assertTrue({"totp", "secret_box"} <= modules, modules)
        dockerfile = self._read("Dockerfile")
        for name in modules | {"__init__"}:
            self.assertIn(f"commitmaster/{name}.py", dockerfile, name)
        self.assertIn("cryptography", self._read("requirements-server.txt"))

    def test_server_runs_from_only_the_files_the_image_contains(self):
        """Mirror the Docker COPY lines in a temp dir and exercise admin login there."""
        with tempfile.TemporaryDirectory() as directory:
            app = os.path.join(directory, "app")
            os.makedirs(os.path.join(app, "commitmaster"))
            shutil.copy(os.path.join(ROOT, "server.py"), app)
            copied = re.search(r"COPY --chown=\S+ (commitmaster/\S+\.py(?: commitmaster/\S+\.py)*) ",
                               self._read("Dockerfile")).group(1).split()
            for name in (os.path.basename(p) for p in copied):
                shutil.copy(os.path.join(ROOT, "commitmaster", name), os.path.join(app, "commitmaster"))
            script = textwrap.dedent("""
                import server
                from commitmaster.totp import totp_at
                c = server.app.test_client()
                r = c.post("/api/admin/login", json={"username_or_email": "img-admin",
                           "password": "Img-Admin-Pass-1", "totp_code": totp_at("JBSWY3DPEHPK3PXP")},
                           headers={"X-CommitMaster-Product": "admin"})
                assert r.status_code == 200, r.get_json()
                print("ok")
            """)
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env.update({"SERVER_DB_PATH": os.path.join(directory, "data", "s.db"),
                        "APP_ENVIRONMENT": "production", "ADMIN_USERNAME": "img-admin",
                        "ADMIN_EMAIL": "img-admin@example.com", "ADMIN_PASSWORD": "Img-Admin-Pass-1",
                        "ADMIN_TOTP_SECRET": "JBSWY3DPEHPK3PXP"})
            os.makedirs(os.path.join(directory, "data"))
            result = subprocess.run([sys.executable, "-c", script], cwd=app, env=env,
                                    capture_output=True, text=True, timeout=90)
            self.assertIn("ok", result.stdout, result.stderr[-3000:])

    def test_gitignore_covers_secrets_and_rotated_logs(self):
        names = [".admin_totp_secret", ".secret_key", ".server_secret_key", "commitmaster.log.1"]
        result = subprocess.run(["git", "-C", ROOT, "check-ignore", "--no-index", *names],
                                capture_output=True, text=True)
        self.assertEqual(sorted(result.stdout.split()), sorted(names), result.stderr)

    def test_database_url_is_reported_not_silently_ignored(self):
        _run("""
            import logging
            seen = []
            class H(logging.Handler):
                def emit(self, record):
                    seen.append(record.getMessage())
            server.logger.addHandler(H())
            server.DATABASE_URL = "postgres://example.invalid/db"
            server._warn_about_storage()
            assert any("only supports SQLite" in m for m in seen), seen
            print("ok")
        """)


if __name__ == "__main__":
    unittest.main()
