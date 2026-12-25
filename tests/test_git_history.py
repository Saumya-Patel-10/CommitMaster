"""Large-repository history: streaming pages, cached counts, incremental index.

Uses small synthetic repositories in a temp dir; no remotes.
"""
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

from commitmaster import commit_engine, git_history

_ENV = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="t@example.test",
            GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="t@example.test")


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True, env=_ENV)


def _commit(repo, n, body=""):
    path = os.path.join(repo, f"f{n % 3}.txt")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"line {n}\n")
    _git(repo, "add", "-A")
    msg = f"feat: change {n}" + (f"\n\n{body}" if body else "")
    _git(repo, "commit", "-q", "-m", msg)


class GitHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cm-hist-")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        for i in range(1, 26):
            _commit(self.repo, i)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stream_pages_are_newest_first_and_bounded(self):
        first = git_history.page(self.repo, 0, 10)
        self.assertEqual([c["subject"] for c in first[:2]], ["feat: change 25", "feat: change 24"])
        self.assertEqual(len(first), 10)
        last = git_history.page(self.repo, 20, 10)
        self.assertEqual([c["subject"] for c in last][-1], "feat: change 1")
        self.assertEqual(len(last), 5)

    def test_stream_can_be_cancelled(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(git_history.Cancelled):
            list(git_history.iter_commits(self.repo, cancel=cancel))

    def test_count_is_cached_until_head_moves(self):
        self.assertEqual(commit_engine.cached_repo_commit_count(self.repo), None)
        self.assertEqual(commit_engine.get_repo_commit_count(self.repo), 25)
        self.assertEqual(commit_engine.cached_repo_commit_count(self.repo), 25)
        _commit(self.repo, 26)
        self.assertIsNone(git_history.cached_count(self.repo))
        self.assertEqual(commit_engine.get_repo_commit_count(self.repo), 26)

    def test_background_count_calls_back_off_the_caller_thread(self):
        done = threading.Event()
        seen = {}

        def ready(n):
            seen["n"], seen["thread"] = n, threading.current_thread().name
            done.set()

        self.assertIsNone(commit_engine.get_repo_commit_count(self.repo, on_ready=ready))
        self.assertTrue(done.wait(30))
        self.assertEqual(seen["n"], 25)
        self.assertTrue(seen["thread"].startswith("cm-history"))

    def test_non_repo_counts_zero(self):
        self.assertEqual(commit_engine.get_repo_commit_count(self.tmp), 0)

    def test_history_loader_parses_numstat_and_multiline_body(self):
        _commit(self.repo, 26, body="first line\nsecond line")
        hist = commit_engine.get_repo_commit_history(self.repo, limit=3)
        self.assertEqual(len(hist), 3)
        top = hist[0]
        self.assertEqual(top["subject"], "feat: change 26")
        self.assertEqual(top["body"], "first line\nsecond line")
        self.assertEqual(top["files_count"], 1)
        self.assertEqual(top["files"][0], {"path": "f2.txt", "added": 1, "removed": 0})
        self.assertEqual(top["total_added"], 1)
        self.assertEqual(len(top["hash"]), 40)

    def test_index_builds_then_updates_incrementally(self):
        idx = git_history.HistoryIndex(self.repo, base_dir=os.path.join(self.tmp, "idx"))
        r = idx.update()
        self.assertTrue(r["rebuilt"])
        self.assertEqual((r["added"], idx.count()), (25, 25))
        self.assertEqual(idx.update()["added"], 0)
        _commit(self.repo, 26)
        _commit(self.repo, 27)
        r = idx.update()
        self.assertFalse(r["rebuilt"])
        self.assertEqual(r["added"], 2)
        self.assertEqual([c["subject"] for c in idx.page(0, 3)],
                         ["feat: change 27", "feat: change 26", "feat: change 25"])
        self.assertEqual(idx.page(26, 5)[0]["subject"], "feat: change 1")
        self.assertEqual([c["subject"] for c in idx.search("change 13")], ["feat: change 13"])

    def test_index_rebuilds_after_history_rewrite(self):
        idx = git_history.HistoryIndex(self.repo, base_dir=os.path.join(self.tmp, "idx"))
        idx.update()
        _git(self.repo, "reset", "-q", "--hard", "HEAD~5")
        _commit(self.repo, 99)
        r = idx.update()
        self.assertTrue(r["rebuilt"])
        self.assertEqual(idx.count(), 21)
        self.assertEqual(idx.page(0, 1)[0]["subject"], "feat: change 99")
        self.assertEqual(idx.search("change 24"), [])


if __name__ == "__main__":
    unittest.main()
