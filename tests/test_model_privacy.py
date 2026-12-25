"""Nothing secret reaches a model, and a switch to a cloud model is never silent."""
import os
import unittest
from unittest import mock

from commitmaster import ai_messages
from commitmaster.file_inspector import redact_secrets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Synthetic values built at runtime so this file holds no secret-shaped literals.
GITHUB_TOKEN = "ghp_" + "A1b2C3d4" * 4 + "Zz99"
AWS_KEY = "AKIA" + "ABCDEFGHIJ012345"
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEsynthetic\nQUJDREVG\n-----END RSA PRIVATE KEY-----"


class TestRedaction(unittest.TestCase):
    def test_known_secret_formats_are_replaced(self):
        text = f'token = "{GITHUB_TOKEN}"\naws = {AWS_KEY}\n{PEM}\nurl = postgres://app:pa55word@db/x'
        out = redact_secrets(text)
        for secret in (GITHUB_TOKEN, AWS_KEY, "MIIEsynthetic", "QUJDREVG", "pa55word"):
            self.assertNotIn(secret, out)
        self.assertIn("[REDACTED:github_pat]", out)
        self.assertIn("[REDACTED:private_key]", out)

    def test_ordinary_code_is_unchanged(self):
        code = "def add(a, b):\n    return a + b  # api_key handled elsewhere\n"
        self.assertEqual(redact_secrets(code), code)

    def test_unterminated_private_key_is_still_removed(self):
        out = redact_secrets("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaA==\n")
        self.assertNotIn("b3BlbnNzaA", out)


class TestPromptsAreRedacted(unittest.TestCase):
    def test_object_and_array_calls_redact_before_sending(self):
        sent = []
        with mock.patch.object(ai_messages, "_chat_json_primary",
                               side_effect=lambda c, m, s, u, t: sent.append(u) or {}), \
             mock.patch.object(ai_messages, "_chat_json_array_primary",
                               side_effect=lambda c, m, s, u, t: sent.append(u) or []):
            ai_messages._chat_json({}, "m", "sys", f"diff {GITHUB_TOKEN}", 10)
            ai_messages._chat_json_array({}, "m", "sys", f"diff {AWS_KEY}", 10)
        self.assertEqual(len(sent), 2)
        self.assertNotIn(GITHUB_TOKEN, sent[0])
        self.assertNotIn(AWS_KEY, sent[1])


class TestCloudFallbackIsVisible(unittest.TestCase):
    CFG = {"ai": {"provider": "ollama", "ai_mode": "both", "fallback_provider": "openai",
                  "openai_api_key": "test-key-not-real"}}

    def setUp(self):
        ai_messages._last_fallback_notice = 0.0

    def test_fallback_notifies_and_is_recorded(self):
        calls = []

        def primary(cfg, model, system, user, tokens):
            if ai_messages.get_active_provider(cfg) == "ollama":
                raise ConnectionError("local model down")
            calls.append(user)
            return {"summary": "ok"}

        with mock.patch.object(ai_messages, "_chat_json_primary", side_effect=primary), \
             mock.patch("commitmaster.ui.notify") as notify:
            result = ai_messages._chat_json(self.CFG, "", "sys", f"x {GITHUB_TOKEN}", 10)
        self.assertEqual(result, {"summary": "ok"})
        notify.assert_called_once()
        self.assertEqual(ai_messages.last_cloud_fallback, "OpenAI")
        self.assertNotIn(GITHUB_TOKEN, calls[0])     # the cloud copy is redacted too

    def test_no_fallback_without_both_mode(self):
        cfg = {"ai": {"provider": "ollama", "ai_mode": "local", "fallback_provider": "openai",
                      "openai_api_key": "test-key-not-real"}}
        with mock.patch.object(ai_messages, "_chat_json_primary", side_effect=ConnectionError("down")):
            with self.assertRaises(ConnectionError):
                ai_messages._chat_json(cfg, "", "sys", "x", 10)
        self.assertIsNone(ai_messages.last_cloud_fallback)


class TestRemovedComponents(unittest.TestCase):
    def test_retired_modules_are_gone(self):
        for name in ("flow", "session_monitor", "settings_ui", "edition"):
            self.assertFalse(os.path.exists(os.path.join(ROOT, "commitmaster", f"{name}.py")), name)

    def test_requirements_keep_crypto_and_drop_unused(self):
        with open(os.path.join(ROOT, "requirements.txt"), encoding="utf-8") as handle:
            reqs = handle.read().lower()
        self.assertIn("cryptography", reqs)
        for unused in ("customtkinter", "matplotlib", "pywebview"):
            self.assertNotIn(unused, reqs)


if __name__ == "__main__":
    unittest.main()
