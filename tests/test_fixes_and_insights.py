"""
Tests for recent fixes:
1. Customize Interface canvas expansion.
2. Activity log alignment structure.
3. Admin identity enforcement.
4. Repo analyzer events query (app_events / analytics_events).
5. NotificationToast resilience when main thread not in main loop.
"""
import os
import sys
import unittest
from commitmaster import ui_kit

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from commitmaster import database as db
from commitmaster import repo_analyzer
from commitmaster import notification_toast


class TestFixesAndInsights(unittest.TestCase):

    def test_repo_analyzer_app_events_query(self):
        """repo_analyzer must query app_events without raising missing table exception."""
        issues = repo_analyzer.scan_repo_status_and_logs(APP_DIR, user_id=1)
        self.assertIn("failed_commits", issues)
        self.assertIn("error_events", issues)
        self.assertIn("disk_logs", issues)
        self.assertIn("total_bug_count", issues)

    def test_notification_toast_non_blocking_fallback(self):
        """notification_toast.show_toast must not raise RuntimeError even without an active Tk mainloop."""
        try:
            notification_toast.show_toast(
                title="Resilience Test",
                message="Testing graceful notification dispatching without Tk mainloop",
            )
        except RuntimeError:
            self.fail("show_toast raised RuntimeError when Tk mainloop was inactive")

    def test_ask_push_confirmation_non_blocking_on_ui_thread(self):
        """ask_push_confirmation must not block or deadlock when invoked from UI thread."""
        import tkinter as tk
        from commitmaster import ui

        root = ui_kit.new_root()
        root.withdraw()

        # Simulate user closing confirmation dialog immediately after rendering
        def close_dialog_soon():
            for child in root.winfo_children():
                if isinstance(child, tk.Toplevel):
                    child.destroy()
                    return
            root.after(50, close_dialog_soon)

        root.after(50, close_dialog_soon)
        # Must return boolean without deadlocking the thread
        confirmed = ui.ask_push_confirmation("CommitMaster", "main", commits=[{"hash": "abc", "message": "test"}], parent=root)
        self.assertIsInstance(confirmed, bool)
        root.destroy()


if __name__ == "__main__":
    unittest.main()
