"""The screens with thousands of changed files: quick to open, never frozen, nothing left out."""
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest import mock

from commitmaster import ai_messages, change_list, commit_composer, commit_engine, git_ops, issue_view
from tests import test_operation_panel as panel_tests
from tests.test_operation_panel import FakeHost, git, make_repo

MANY = 1500


def fill(repo, count, text="value = {n}\n"):
    names = []
    for n in range(count):
        folder = os.path.join(repo, f"pkg{n % 30}")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, f"file_{n}.py"), "w", encoding="utf-8") as handle:
            handle.write(text.format(n=n))
        names.append(f"pkg{n % 30}/file_{n}.py")
    return names


class ScreenCase(unittest.TestCase):
    setUp = panel_tests.TestComposerThroughPanel.setUp
    _cleanup = panel_tests.TestComposerThroughPanel._cleanup
    pump = panel_tests.TestComposerThroughPanel.pump

    def make(self, count, drafts=True):
        repo = os.path.join(self.tmp, "repo")
        make_repo(repo)
        names = fill(repo, count)
        host = FakeHost(self.root, repo, names)
        if not drafts:
            host._gd_drafts.clear()
        self.done = []
        composer = commit_composer.CommitComposer(self.root, host, {}, on_done=lambda: self.done.append(1))
        composer.pack()
        return repo, names, host, composer

    def finish(self, composer, timeout=90):
        return self.pump(lambda: composer.panel is not None and composer.panel.op.finished and not composer._busy,
                         timeout)


class TestComposer(ScreenCase):
    def test_separate_commits_with_missing_summaries_written_from_the_changes(self):
        repo, names, host, composer = self.make(MANY, drafts=False)
        self.assertEqual(len(composer._fields), commit_composer.PAGE_SIZE)
        with mock.patch.object(commit_composer.messagebox, "askyesno", return_value=True) as asked, \
                mock.patch.object(ai_messages, "_chat_json", side_effect=AssertionError("no model here")):
            composer.commit(push=False)
            gap = self.finish(composer)
        self.assertIn("1,500 of 1,500 files have no Summary", asked.call_args.args[1])
        op = composer.panel.op
        self.assertEqual(op.state, git_ops.SUCCEEDED, op.error)
        self.assertEqual(git(repo, "rev-list", "--count", "HEAD"), str(MANY + 1))
        self.assertEqual(git(repo, "status", "--porcelain"), "")
        self.assertEqual(self.done, [1])
        self.assertLess(gap, 1.0, "the window froze")
        rows = commit_composer.db.log_commits.call_args.args[2]
        self.assertEqual(len(rows), MANY)

    def test_declining_to_write_summaries_commits_nothing(self):
        repo, _names, _host, composer = self.make(20, drafts=False)
        with mock.patch.object(commit_composer.messagebox, "askyesno", return_value=False):
            composer.commit(push=False)
        self.assertFalse(composer._busy)
        self.assertEqual(git(repo, "rev-list", "--count", "HEAD"), "1")

    def test_pages_keep_what_was_typed(self):
        _repo, names, host, composer = self.make(20)
        composer._fields[names[0]][0].set_value("feat: typed by hand")
        composer._harvest()
        composer._page = 3
        composer.render_body()
        self.assertEqual(list(composer._fields), names[18:])
        self.assertEqual(host._gd_drafts[names[0]]["summary"], "feat: typed by hand")

    def test_every_file_the_commit_would_refuse_is_in_the_warning(self):
        repo, names, host, composer = self.make(12)
        with mock.patch.object(commit_composer.commit_core, "working_tree_secrets",
                               return_value={names[3]: ["token"]}), \
                mock.patch.object(commit_composer.ui, "ask_pre_commit_issues_warning", return_value=False) as asked:
            composer.commit(push=False)
            self.pump(lambda: not composer._busy, 30)
        self.assertEqual(asked.call_args.args[0][names[3]][0]["type"], "secret_leak")
        self.assertEqual(git(repo, "rev-list", "--count", "HEAD"), "1")

    def test_refused_files_can_be_left_out_and_the_rest_committed(self):
        repo, names, host, composer = self.make(12)
        host._gd_commit_mode_var.set("all")
        host._gd_unified = {"summary": "feat: add files", "description": ""}
        composer.render_body(harvest=False)
        op = git_ops.GitOperation("commit", repo)
        op.commit_state, op.problems = "failed", {names[5]: "cannot be read"}
        with mock.patch.object(commit_composer.messagebox, "askyesno", return_value=True) as asked:
            composer._op_finished(op)
            self.finish(composer)
        self.assertIn(names[5], asked.call_args.args[1])
        self.assertIn("other 11 files", asked.call_args.args[1])
        self.assertEqual(len(git(repo, "show", "--name-only", "--format=", "HEAD").splitlines()), 11)

    def test_a_partial_batch_can_still_be_pushed(self):
        repo, names, _host, composer = self.make(3)
        op = git_ops.GitOperation("commit_push", repo)
        op.commit_state, op.push_state, op.partial = "done", "cancelled", True
        op.result_files, op.commit_shas, op.problems = names[:2], ["a", "b"], {names[2]: "possible secret"}
        op.commit_summary = "2 of 3 commits created"
        with mock.patch.object(commit_composer.messagebox, "askyesno", return_value=True) as asked, \
                mock.patch.object(composer, "push_only") as push:
            composer._op_finished(op)
        self.assertIn(names[2], asked.call_args.args[1])
        push.assert_called_once()
        self.assertEqual(self.done, [1])


class TestChangeList(ScreenCase):
    def test_thousands_of_rows_open_select_and_scan_without_freezing(self):
        repo, names, host, _composer = self.make(5)
        names = fill(repo, 5000)
        with open(os.path.join(repo, names[7]), "w", encoding="utf-8") as handle:
            handle.write("def broken(:\n")
        changes = [("??", n) for n in names]
        host._gd_staged_vars.clear()
        commit_composer.sync_selection(host, changes, ["file_9.py"])
        started = time.monotonic()
        files = change_list.ChangeList(self.root, host, changes)
        files.pack()
        self.root.update()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIn("4,999 of 5,000", files.count.cget("text"))
        files.toggle_all()
        self.assertIn("5,000 of 5,000", files.count.cget("text"))
        host._gd_staged_vars[names[0]].set(False)
        self.pump(lambda: "4,999" in files.count.cget("text"), 5)
        self.assertEqual(files.tree.set("0", "on"), change_list.OFF)
        files.tree.focus("0")
        files._space(None)
        self.assertTrue(host._gd_staged_vars[names[0]].get())
        found = []
        files.scan(repo, found.append)
        gap = self.pump(lambda: found, 60)
        self.assertLess(gap, 1.0)
        self.assertIn("Error", files.tree.set("7", "issue"))
        self.assertIn(names[7], found[0])

    def test_long_finding_lists_name_every_file(self):
        issues = {f"f{n}.py": [{"severity": "warning", "title": "w"}] for n in range(300)}
        issues["key.py"] = [{"severity": "security", "title": "Possible secret"}]
        shown, listed = issue_view.split_for_display(issues)
        self.assertEqual(shown[0][0], "key.py")
        self.assertEqual({p for p, _ in shown + listed}, set(issues))
        box = issue_view.build_remaining_list(self.root, listed, issue_view.default_palette())
        text = [w for w in box.winfo_children()[1].winfo_children() if isinstance(w, tk.Text)][0].get("1.0", "end")
        self.assertTrue(all(p in text for p, _ in listed))


class TestWindowsOpenedInARow(unittest.TestCase):
    CODE = """
import gc, threading, tkinter as tk
from commitmaster import ui_kit
gc.disable()
root = {make}
root.cycle = root
root.withdraw(); root.destroy(); del root
worker = threading.Thread(target=gc.collect); worker.start(); worker.join()
print("alive", flush=True)
"""

    def run_code(self, make):
        return subprocess.run([sys.executable, "-c", self.CODE.format(make=make)], capture_output=True, text=True,
                              timeout=60)

    def test_a_closed_window_collected_on_a_worker_does_not_end_the_program(self):
        self.assertIn("alive", self.run_code("ui_kit.new_root()").stdout)

    def test_every_main_window_uses_the_safe_constructor(self):
        for folder in (".", "commitmaster"):
            for name in os.listdir(folder):
                if name.endswith(".py") and name != "ui_kit.py":
                    with open(os.path.join(folder, name), encoding="utf-8") as handle:
                        self.assertNotIn("tk.Tk()", handle.read(), name)


class TestDiffsAndMessages(unittest.TestCase):
    def repo(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        repo = os.path.join(folder.name, "r")
        make_repo(repo)
        return repo

    def test_bulk_diffs_cover_changed_new_deleted_odd_and_large_files(self):
        repo = self.repo()
        names = fill(repo, 130) + ["naïve [x].py", "gone.py"]
        for name in names[-2:]:
            with open(os.path.join(repo, name), "w", encoding="utf-8") as handle:
                handle.write("old\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "files")
        fill(repo, 130, "changed = {n}\n")
        with open(os.path.join(repo, names[-2]), "w", encoding="utf-8") as handle:
            handle.write("newer\n")
        os.remove(os.path.join(repo, "gone.py"))
        with open(os.path.join(repo, "new.py"), "w", encoding="utf-8") as handle:
            handle.write("fresh\n")
        with open(os.path.join(repo, "big.bin"), "wb") as handle:
            handle.truncate(5 * 1024 * 1024)
        wanted = names + ["new.py", "big.bin"]
        got = dict(commit_engine.file_diffs(repo, wanted))
        self.assertEqual(list(got), wanted)
        self.assertIn("+changed = 129", got[names[129]])
        self.assertIn("+newer", got["naïve [x].py"])
        self.assertIn("-old", got["gone.py"])
        self.assertIn("fresh", got["new.py"])
        self.assertIn("not read", got["big.bin"])

    def test_model_time_budget_falls_back_to_the_changes(self):
        repo = self.repo()
        names = fill(repo, 50)
        calls = []

        def slow(*_args):
            calls.append(1)
            time.sleep(0.02)
            return {"summary": "feat: by the model", "description": ""}
        with mock.patch.object(ai_messages, "resolve_active_model", return_value="m"), \
                mock.patch.object(ai_messages, "_ai_message_for_file", side_effect=slow), \
                mock.patch.object(ai_messages, "_chat_json", side_effect=RuntimeError):
            result = ai_messages.generate_file_comments({"ai": {"batch_budget_seconds": 0.05}}, repo, names)
        self.assertLess(len(calls), 10)
        self.assertEqual(result["model_files"], len(calls))
        self.assertTrue(all(result["file_comments"][n] for n in names))
        self.assertIn("50 files changed", result["description"])


if __name__ == "__main__":
    unittest.main()
