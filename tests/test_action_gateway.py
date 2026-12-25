"""The permission gateway: exact-operation, single-use approvals; model requests limited."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest

from commitmaster import action_gateway as gw
from commitmaster import git_safety
from commitmaster.action_gateway import ActionRequest, PermissionDenied

GITHUB_TOKEN = "ghp_" + "Q9w8E7r6" * 4 + "Tt11"     # synthetic, built at runtime


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


class TestApprovals(unittest.TestCase):
    def req(self, **kw):
        base = dict(action="shell", target="C:/repo", params={"command": "pytest -q"}, origin="model")
        base.update(kw)
        return ActionRequest.build(base.pop("action"), base.pop("target"), base.pop("params"), **base)

    def test_approval_is_single_use(self):
        r = self.req()
        a = gw.approve(r)
        gw.authorize(r, a)
        with self.assertRaises(PermissionDenied):
            gw.authorize(r, a)

    def test_approval_is_bound_to_exact_parameters(self):
        a = gw.approve(self.req())
        with self.assertRaises(PermissionDenied):
            gw.authorize(self.req(params={"command": "pytest -q tests/other"}), a)

    def test_approval_expires(self):
        r = self.req()
        a = gw.approve(r, ttl=0.01)
        time.sleep(0.05)
        with self.assertRaises(PermissionDenied):
            gw.authorize(r, a)

    def test_forged_approval_is_refused(self):
        r = self.req()
        forged = gw.Approval(r.digest(), "not-issued", time.monotonic() + 60)
        with self.assertRaises(PermissionDenied):
            gw.authorize(r, forged)

    def test_model_requests_ignore_confirmed_flag(self):
        with self.assertRaises(PermissionDenied):
            gw.authorize(self.req(), confirmed=True)

    def test_user_confirmed_path_still_works(self):
        gw.authorize(self.req(origin="user"), confirmed=True)

    def test_model_cannot_get_approval_for_forbidden_actions(self):
        for params in ({"command": "git push --force origin main"}, {"command": "rm -rf build"},
                       {"command": "cat ~/.ssh/id_rsa"}, {"command": "sudo pip install x"},
                       {"command": "git config core.hooksPath /tmp"}, {"command": "git commit --no-verify"}):
            with self.assertRaises(PermissionDenied, msg=params):
                gw.approve(self.req(params=params))

    def test_unknown_action_refused(self):
        with self.assertRaises(PermissionDenied):
            gw.authorize(ActionRequest.build("format_disk", "C:/", {}), confirmed=True)

    def test_audit_log_holds_no_parameters(self):
        gw.authorize(self.req(origin="user", params={"command": "echo hunter2"}), confirmed=True)
        self.assertNotIn("hunter2", repr(gw.audit_log()))


class TestGitPaths(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="cm-gw-")
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@commitmaster.local")
        self._write("readme.txt", "hello\n")

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def _write(self, name, text):
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_commit_with_exact_approval(self):
        req = git_safety.commit_request(self.repo, ["readme.txt"], "docs: add readme")
        summary = git_safety.commit_authorized(self.repo, ["readme.txt"], "docs: add readme",
                                               approval=gw.approve(req))
        self.assertIn("docs: add readme", summary)

    def test_approval_for_other_message_refused(self):
        req = git_safety.commit_request(self.repo, ["readme.txt"], "docs: add readme")
        with self.assertRaises(git_safety.GitError):
            git_safety.commit_authorized(self.repo, ["readme.txt"], "feat: something else",
                                         approval=gw.approve(req))

    def test_model_origin_needs_approval(self):
        with self.assertRaises(git_safety.GitError):
            git_safety.commit_authorized(self.repo, ["readme.txt"], "docs: add", confirmed=True, origin="model")

    def test_staged_secret_blocks_even_confirmed_commit(self):
        self._write("config.py", f'TOKEN = "{GITHUB_TOKEN}"\n')
        with self.assertRaises(git_safety.GitError) as ctx:
            git_safety.commit_authorized(self.repo, ["config.py"], "chore: config", confirmed=True)
        self.assertIn("config.py", str(ctx.exception))
        self.assertNotIn(GITHUB_TOKEN, str(ctx.exception))

    def test_acknowledged_secret_path_may_commit(self):
        self._write("fixture.py", f'TOKEN = "{GITHUB_TOKEN}"\n')
        git_safety.commit_authorized(self.repo, ["fixture.py"], "test: add fixture", confirmed=True,
                                     acknowledged_secret_paths=["fixture.py"])

    def test_scan_reads_staged_snapshot(self):
        self._write("a.py", "x = 1\n")
        _git(self.repo, "add", "a.py")
        self.assertEqual(git_safety.staged_secret_findings(self.repo, ["a.py"]), {})
        self.assertEqual(git_safety.staged_secret_findings(self.repo, ["gone.py"]), {})

    def test_push_requires_approval_or_confirmation(self):
        result = git_safety.push_authorized(self.repo, "origin", "main")
        self.assertEqual(result.outcome, "failed")
        model = git_safety.push_authorized(self.repo, "origin", "main", confirmed=True, origin="model")
        self.assertEqual(model.outcome, "failed")


if __name__ == "__main__":
    unittest.main()
