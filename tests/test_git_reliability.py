"""Local git reliability. Uses disposable repositories only."""
import os
import subprocess
import sys
import tempfile
import unittest

from commitmaster import git_safety
from commitmaster.commit_engine import GitError


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True)


def _init(path):
    os.makedirs(path, exist_ok=True)
    subprocess.run(["git", "init", path], check=True, capture_output=True)
    _git(path, "config", "user.email", "git-test@example.com")
    _git(path, "config", "user.name", "Git Test")


class TestGitReliability(unittest.TestCase):
    def test_commit_refuses_without_confirmation_and_does_not_add_extra_files(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = os.path.join(directory, "repo")
            _init(repo)
            open(os.path.join(repo, "keep.txt"), "w", encoding="utf-8").write("one\n")
            _git(repo, "add", "keep.txt")
            _git(repo, "commit", "-m", "init")
            open(os.path.join(repo, "wanted.txt"), "w", encoding="utf-8").write("wanted\n")
            open(os.path.join(repo, "extra.txt"), "w", encoding="utf-8").write("extra\n")
            with self.assertRaises(GitError):
                git_safety.commit_authorized(repo, ["wanted.txt"], "add wanted", confirmed=False)
            summary = git_safety.commit_authorized(repo, ["wanted.txt"], "add wanted", confirmed=True)
            self.assertIn("add wanted", summary)
            status = subprocess.run(["git", "-C", repo, "status", "--porcelain"], check=True, capture_output=True, text=True)
            self.assertIn("extra.txt", status.stdout)
            self.assertNotIn("wanted.txt", status.stdout)

    def test_commit_refuses_a_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = os.path.join(directory, "repo")
            _init(repo)
            os.makedirs(os.path.join(repo, "nested"))
            open(os.path.join(repo, "nested", "a.txt"), "w", encoding="utf-8").write("a\n")
            with self.assertRaises(GitError):
                git_safety.commit_authorized(repo, ["nested"], "add nested", confirmed=True)

    def test_push_success_then_no_remote_update_and_no_force(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = os.path.join(directory, "ledger.json")
            os.environ["COMMITMASTER_PUSH_LEDGER"] = ledger
            origin = os.path.join(directory, "origin.git")
            subprocess.run(["git", "init", "--bare", origin], check=True, capture_output=True)
            repo = os.path.join(directory, "repo")
            _init(repo)
            open(os.path.join(repo, "file.txt"), "w", encoding="utf-8").write("v1\n")
            git_safety.commit_authorized(repo, ["file.txt"], "first", confirmed=True)
            _git(repo, "remote", "add", "origin", origin)
            _git(repo, "branch", "-M", "main")
            first = git_safety.push_authorized(repo, "origin", "main", confirmed=True, remote_url=origin)
            self.assertEqual(first.outcome, "success", first.message)
            second = git_safety.push_authorized(repo, "origin", "main", confirmed=True, remote_url=origin)
            self.assertEqual(second.outcome, "no_remote_update", second.message)
            with self.assertRaises(GitError):
                git_safety._run(["git", "-C", repo, "push", "--force", "origin", "main"])
            refused = git_safety.push_authorized(repo, "origin", "main", confirmed=False, remote_url=origin)
            self.assertEqual(refused.outcome, "failed")

    def test_uncertain_push_is_not_retried(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = os.path.join(directory, "ledger.json")
            os.environ["COMMITMASTER_PUSH_LEDGER"] = ledger
            repo = os.path.join(directory, "repo")
            _init(repo)
            open(os.path.join(repo, "file.txt"), "w", encoding="utf-8").write("v1\n")
            git_safety.commit_authorized(repo, ["file.txt"], "first", confirmed=True)
            classified = git_safety.classify_push_result(1, "", "RPC failed; the remote end hung up unexpectedly", "abc", None)
            self.assertEqual(classified.outcome, "uncertain")
            git_safety.mark_uncertain(repo, "main", classified.message)
            blocked = git_safety.push_authorized(repo, "origin", "main", confirmed=True, remote_url="/tmp/does-not-matter")
            self.assertEqual(blocked.outcome, "uncertain")
            self.assertIn("Not retrying", blocked.message)

    def test_token_is_not_placed_on_the_command_builder(self):
        engine_target = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(__file__)), "commitmaster", "commit_engine.py"))
        with open(engine_target, "r", encoding="utf-8") as f:
            source = f.read()
        self.assertNotIn("{token}@", source)
        with tempfile.TemporaryDirectory() as directory:
            repo = os.path.join(directory, "repo")
            _init(repo)
            from commitmaster import commit_engine
            with self.assertRaises(GitError):
                commit_engine.git(repo, "commit", "--no-verify", "-m", "bypass")

    def test_non_ascii_filename_commits_cleanly(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = os.path.join(directory, "repo")
            _init(repo)
            from commitmaster import commit_engine
            open(os.path.join(repo, "init.txt"), "w", encoding="utf-8").write("init\n")
            git_safety.commit_authorized(repo, ["init.txt"], "init", confirmed=True)
            fname = "café_notes.txt"
            open(os.path.join(repo, fname), "w", encoding="utf-8").write("notes\n")
            summary = git_safety.commit_authorized(repo, [fname], "add café notes", confirmed=True)
            self.assertIn("café", summary)
            open(os.path.join(repo, fname), "w", encoding="utf-8").write("updated notes\n")
            res = commit_engine.stage_and_commit_individual(
                repo, [(fname, "update café notes")], confirmed=True
            )
            self.assertEqual(len(res), 1)
            commit_engine.invalidate_changes_cache(repo)
            self.assertFalse(commit_engine.uncommitted_changes(repo))

    def test_push_custom_remote_non_github_fallback_and_missing_remote(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = os.path.join(directory, "ledger.json")
            os.environ["COMMITMASTER_PUSH_LEDGER"] = ledger
            from commitmaster import commit_engine
            repo = os.path.join(directory, "repo")
            _init(repo)
            _git(repo, "branch", "-M", "main")
            open(os.path.join(repo, "a.txt"), "w", encoding="utf-8").write("a\n")
            git_safety.commit_authorized(repo, ["a.txt"], "init", confirmed=True)

            # No remote configured -> explicit friendly failure
            no_rem = commit_engine.push(repo, confirmed=True)
            self.assertEqual(no_rem.outcome, "failed")
            self.assertIn("No git remote", no_rem.message)

            # Non-GitHub bare remote under non-origin remote name + GitHub PAT account
            bare = os.path.join(directory, "upstream.git")
            subprocess.run(["git", "init", "--bare", bare], check=True, capture_output=True)
            _git(repo, "remote", "add", "upstream", bare)
            fake_acc = {
                "github_username": "octocat",
                "github_token": "ghp_should_not_block_local_push",
                "account_name": "Work",
            }
            res = commit_engine.push_repo_with_account(repo, fake_acc, confirmed=True)
            self.assertEqual(res.outcome, "success", res.message)

    def test_display_branch_and_ensure_author_identity(self):
        from unittest import mock
        from commitmaster import commit_engine
        with tempfile.TemporaryDirectory() as directory:
            repo = os.path.join(directory, "unborn")
            os.makedirs(repo, exist_ok=True)
            subprocess.run(["git", "init", "-b", "main", repo], check=True, capture_output=True)
            self.assertEqual(commit_engine.current_branch(repo), "unknown")
            self.assertEqual(commit_engine.display_branch(repo), "main")

            empty_global = os.path.join(directory, "empty_gitconfig")
            open(empty_global, "w", encoding="utf-8").close()
            with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": empty_global, "GIT_CONFIG_NOSYSTEM": "1"}):
                commit_engine.ensure_author_identity(
                    repo,
                    account=None,
                    user={"username": "saumya", "display_name": "Saumya Patel", "email": "saumya@example.com"},
                )
            open(os.path.join(repo, "first.txt"), "w", encoding="utf-8").write("hello\n")
            summary = git_safety.commit_authorized(repo, ["first.txt"], "initial commit", confirmed=True)
            self.assertIn("initial commit", summary)
            self.assertEqual(commit_engine.current_branch(repo), "main")


if __name__ == "__main__":
    unittest.main()
