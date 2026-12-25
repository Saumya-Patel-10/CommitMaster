"""The batch commit engine: big batches, awkward files, hooks, secrets, cancel, and pushing it all.

Real git, throwaway repositories, and only local bare folders as remotes.
"""
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from commitmaster import commit_core, commit_engine, git_ops, git_safety

BIG = 1200
SECRET = "AWS_KEY = '" + "AKIA" + "QWERTYUIOPASDFGH" + "'\n"


def git(repo, *args, check=True):
    result = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                            encoding="utf-8", stdin=subprocess.DEVNULL)
    if check and result.returncode != 0:
        raise AssertionError(f"git {args}: {result.stderr}")
    return result.stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cm-core-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "repo")
        self.new_repo(self.repo)
        self.write("a.txt", "one\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "init")

    @staticmethod
    def new_repo(path):
        subprocess.run(["git", "init", "-q", "-b", "main", path], check=True, capture_output=True)
        for key, value in (("user.name", "T"), ("user.email", "t@example.com"), ("commit.gpgsign", "false"),
                           ("core.hooksPath", ".git/hooks")):
            git(path, "config", key, value)

    def write(self, rel, text):
        full = os.path.join(self.repo, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        return rel

    def many(self, count):
        # Long names, so the list is several times the Windows command-line limit.
        return [self.write(f"src/a_rather_long_package_name_{i % 25:02}/components/some_module_{i:05}.py",
                           f"def f{i}():\n    return {i}\n") for i in range(count)]

    def pending(self):
        return commit_engine.uncommitted_changes(self.repo, force=True, track_logs=True)

    def count(self):
        return int(git(self.repo, "rev-list", "--count", "HEAD"))

    def series(self, paths, **kw):
        return git_safety.commit_series_authorized(
            self.repo, [(p, f"chore: update {p}") for p in paths], confirmed=True, **kw)


class TestBigBatches(RepoCase):
    def test_over_a_thousand_files_in_one_commit(self):
        paths = self.many(BIG)
        self.assertGreater(sum(map(len, paths)), 32_767)
        git_safety.commit_authorized(self.repo, paths, "feat: big", confirmed=True)
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.pending(), [])

    def test_over_a_thousand_separate_commits_then_push_them_all(self):
        paths = self.many(BIG)
        bare = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", bare], check=True, capture_output=True)
        git(self.repo, "remote", "add", "origin", bare)

        def push(cancel=None, on_stage=None, on_line=None):
            return git_safety.push_authorized(self.repo, "origin", "main", confirmed=True, remote_url=bare,
                                              remote_name="origin", cancel=cancel, on_stage=on_stage, on_line=on_line)

        op = git_ops.start_operation("commit_push", self.repo, lambda o: git_ops.run_commit_and_push(
            o, self.repo, files=paths, pairs=[(p, f"feat: add module {i}") for i, p in enumerate(paths)], push=True, push_fn=push))
        self.assertTrue(op.wait(300))
        self.assertEqual((op.state, op.push_state, op.error), (git_ops.SUCCEEDED, "success", ""))
        self.assertEqual(self.count(), BIG + 1)
        self.assertEqual(self.pending(), [])
        self.assertEqual(git(bare, "rev-parse", "main"), git(self.repo, "rev-parse", "HEAD"))
        self.assertEqual(int(git(bare, "rev-list", "--count", "main")), BIG + 1)
        # Each commit holds exactly its own file and message, in the order given.
        self.assertEqual(git(self.repo, "show", "--name-only", "--format=%s", "HEAD").split("\n\n"),
                         ["feat: add module 1199", paths[-1]])
        self.assertEqual(git(self.repo, "for-each-ref", "refs/commitmaster"), "")


class TestAwkwardFiles(RepoCase):
    def test_deletions_renames_unicode_and_spaces_leave_nothing_pending(self):
        for name in ("gone.txt", "old name.txt", "dir/x.txt"):
            self.write(name, name * 20)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "more")
        os.remove(os.path.join(self.repo, "gone.txt"))
        git(self.repo, "mv", "old name.txt", "new name.txt")
        shutil.rmtree(os.path.join(self.repo, "dir"))
        self.write("dir", "a file where a folder was")
        self.write("naïve 文件.txt", "x")
        paths = [p for _s, p in self.pending()]
        self.assertIn("old name.txt", paths)
        done, problems = self.series(paths)
        self.assertEqual(problems, {})
        self.assertEqual(len(done), len(paths))
        self.assertEqual(self.pending(), [])

    def test_file_untracked_and_ignored_is_committed_as_a_removal_and_kept_on_disk(self):
        self.write("app.log", "x")
        git(self.repo, "add", "-f", "app.log")
        git(self.repo, "commit", "-qm", "log")
        self.write(".gitignore", "*.log\n")
        git(self.repo, "rm", "-q", "--cached", "app.log")
        git_safety.commit_authorized(self.repo, ["app.log", ".gitignore"], "chore: untrack", confirmed=True)
        self.assertEqual(git(self.repo, "ls-files", "app.log"), "")
        self.assertTrue(os.path.exists(os.path.join(self.repo, "app.log")))
        self.assertEqual(self.pending(), [])

    def test_momentary_lock_is_retried_and_a_permanent_one_is_named(self):
        good, bad = self.write("good.txt", "g"), self.write("bad.txt", "b")
        real, calls = git_safety._run, []

        def flaky(cmd, **kw):
            if "--stdin" in cmd and "update-index" in cmd:
                calls.append(1)
                if b"bad.txt" in kw["stdin_data"] or len(calls) == 1:
                    return subprocess.CompletedProcess(cmd, 128, "", "error: open(\"bad.txt\"): Permission denied")
            return real(cmd, **kw)

        with mock.patch.object(commit_core, "_RETRY_DELAYS", (0.01, 0.01)), \
                mock.patch.object(git_safety, "_run", side_effect=flaky):
            done, problems = self.series([good, bad])
        self.assertEqual([p for p, _ in done], [good])
        self.assertEqual(list(problems), [bad])
        self.assertIn("Permission denied", problems[bad])
        self.assertEqual([p for _s, p in self.pending()], [bad])

    def test_first_commit_of_a_new_repository(self):
        self.repo = os.path.join(self.tmp, "fresh")
        self.new_repo(self.repo)
        paths = [self.write("x.txt", "x"), self.write("y/z.txt", "z")]
        done, problems = self.series(paths)
        self.assertEqual((len(done), problems, self.count(), self.pending()), (2, {}, 2, []))

    def test_files_not_selected_keep_their_staging(self):
        self.write("a.txt", "two\n")
        git(self.repo, "add", "a.txt")
        self.series([self.write("b.txt", "b")])
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "a.txt")

    def test_oversized_file_is_refused_only_for_github(self):
        big, small = self.write("big.bin", "x" * 2000), self.write("small.txt", "s")
        with mock.patch.object(commit_core, "GITHUB_FILE_LIMIT", 1000):
            git(self.repo, "remote", "add", "origin", "https://github.com/example/example.git")
            done, problems = self.series([big, small])
            self.assertEqual([p for p, _ in done], [small])
            self.assertIn("100 MB", problems[big])
            git(self.repo, "remote", "set-url", "origin", "https://git.example.com/x.git")
            self.assertEqual(self.series([big])[1], {})


class TestSecrets(RepoCase):
    def test_new_secret_blocks_until_acknowledged_and_the_value_is_never_shown(self):
        path = self.write("conf.py", SECRET)
        self.assertEqual(list(commit_core.working_tree_secrets(self.repo, [path])), [path])
        with self.assertRaises(git_safety.GitError) as caught:
            git_safety.commit_authorized(self.repo, [path], "feat: conf", confirmed=True)
        self.assertEqual(list(caught.exception.problems), [path])
        self.assertNotIn("AKIA", str(caught.exception))
        git_safety.commit_authorized(self.repo, [path], "feat: conf", confirmed=True, acknowledged_secret_paths=[path])
        self.assertEqual(self.pending(), [])

    def test_secret_already_in_history_does_not_block_other_edits(self):
        path = self.write("conf.py", SECRET)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "old secret")
        self.write("conf.py", SECRET + "x = 1\n")
        self.assertEqual(commit_core.working_tree_secrets(self.repo, [path]), {})
        self.assertEqual(self.series([path])[1], {})

    def test_failed_scan_blocks_everything(self):
        path = self.write("ok.py", "x = 1\n")
        with mock.patch.object(commit_core, "_read_blobs", side_effect=OSError("no")):
            done, problems = self.series([path])
        self.assertEqual(done, [])
        self.assertIn("scan failed", problems[path])


class TestHooksAndCancel(RepoCase):
    def hook(self, body):
        with open(os.path.join(self.repo, ".git", "hooks", "pre-commit"), "w", newline="\n") as handle:
            handle.write("#!/bin/sh\n" + body)
        os.chmod(handle.name, 0o755)

    def test_hooks_run_for_every_separate_commit(self):
        self.hook("git diff --cached --name-only | grep -q blocked && exit 1\necho x >> \"$(git rev-parse --git-dir)/ran\"\nexit 0\n")
        paths = [self.write(n, n) for n in ("one.txt", "blocked.txt", "two.txt")]
        done, problems = self.series(paths)
        self.assertEqual([p for p, _ in done], ["one.txt", "two.txt"])
        self.assertEqual(list(problems), ["blocked.txt"])
        with open(os.path.join(self.repo, ".git", "ran")) as handle:
            self.assertEqual(len(handle.readlines()), 2)
        self.assertEqual([p for _s, p in self.pending()], ["blocked.txt"])

    def test_a_hook_that_always_fails_stops_early(self):
        self.hook("exit 1\n")
        done, problems = self.series([self.write(f"f{i}.txt", "x") for i in range(12)])
        self.assertEqual((done, len(problems)), ([], 12))
        self.assertEqual(sum("not tried" in why for why in problems.values()), 7)

    def test_cancel_leaves_history_and_pending_files_untouched(self):
        paths = self.many(30)
        cancel = threading.Event()

        def on_stage(name, _detail=""):
            if name == "committing":
                cancel.set()

        with self.assertRaises(git_safety.OperationCancelled):
            self.series(paths, cancel=cancel, on_stage=on_stage)
        self.assertEqual(self.count(), 1)
        self.assertEqual(len(self.pending()), 30)
        self.assertEqual(git(self.repo, "for-each-ref", "refs/commitmaster"), "")

    def test_commit_made_meanwhile_is_never_overwritten(self):
        path = self.write("mine.txt", "m")
        real = commit_core.CommitJob._series_bulk

        def raced(job, todo):
            git(self.repo, "commit", "-q", "--allow-empty", "-m", "someone else")
            return real(job, todo)

        with mock.patch.object(commit_core.CommitJob, "_series_bulk", raced), \
                mock.patch.object(commit_core, "_RETRY_DELAYS", ()):
            with self.assertRaises(git_safety.GitError):
                self.series([path])
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "someone else")
        self.assertEqual([p for _s, p in self.pending()], [path])


class TestPushFailures(unittest.TestCase):
    def test_reasons_the_user_can_act_on(self):
        for text, reason in (
            ("remote: error: GH001: Large files detected.\n! [remote rejected] (pre-receive hook declined)", "too_large"),
            ("remote: error: GH013: Repository rule violations\nremote: - Push cannot contain secrets", "secret_blocked"),
            ("! [remote rejected] main (protected branch hook declined)", "protected_branch"),
        ):
            self.assertEqual(git_safety.classify_failure(text)[0], reason)


if __name__ == "__main__":
    unittest.main()
