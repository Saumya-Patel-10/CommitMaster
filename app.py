"""
CommitMaster — the desktop app.
===============================
One app for everyone: sign in, then the user workspace. There is no administrator
in this app and no way to open one from it. Administration is a separate program
with its own credentials (admin_terminal.py), which is never packaged with the app.

A fresh install always starts at the sign-in screen and shows nobody's details.
An account that is an administrator on a cloud server gets the same standard
workspace as everyone else, and its session is never saved on the device.

Run: python app.py
"""
import os
import sys
import json
import tkinter as tk
from tkinter import messagebox

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from commitmaster import ui_kit
from commitmaster import paths
from commitmaster import database as db
from commitmaster import account_manager
from commitmaster.login_window import LoginWindow

_TOKEN_FILE = paths.get_token_path()


def _save_token(token: str) -> None:
    try:
        with open(_TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump({"token": token}, f)
    except Exception:
        pass


def _load_token() -> str:
    try:
        if os.path.exists(_TOKEN_FILE):
            with open(_TOKEN_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("token", "") or ""
    except Exception:
        pass
    return ""


def _clear_token() -> None:
    try:
        if os.path.exists(_TOKEN_FILE):
            os.remove(_TOKEN_FILE)
    except Exception:
        pass


def _resume_saved_session():
    """
    Return the user for a previously signed-in session ONLY if its token is still valid.
    An administrator account is never resumed: it always signs in with a password.
    """
    active_id = account_manager.get_active_account_id()
    if active_id is None:
        return None
    token = _load_token()
    if not token:
        return None
    try:
        user = db.validate_session_token(token)
    except Exception:
        user = None
    if not user:
        return None
    user = dict(user)
    if user.get("id") != active_id:
        return None
    if account_manager.is_privileged(user):
        _clear_token()
        try:
            account_manager.clear_active_account()
        except Exception:
            pass
        return None
    return user


def _run_first_run_setup() -> None:
    """Show the local model setup wizard once on a fresh install. Never blocks start-up."""
    try:
        from commitmaster import ai_setup
        if not ai_setup.needs_first_run_setup():
            return
        from commitmaster.setup_wizard import SetupWizard
        SetupWizard().run()
    except Exception:
        import traceback
        traceback.print_exc()


def _auto_configure_ai_async() -> None:
    """After sign-in, detect/start the local model server and fill in port, URL and model."""
    import threading

    def work():
        try:
            from commitmaster import ai_setup
            ai_setup.auto_configure()
        except Exception:
            pass

    threading.Thread(target=work, daemon=True, name="ai-autoconfig").start()


def _sign_in():
    """Show the sign-in screen. Returns the user, or None if the window was closed."""
    result = {"user": None}

    def on_login_success(u: dict):
        result["user"] = u

    win = LoginWindow(on_success=on_login_success)
    win.run()
    user = result["user"] or getattr(win, "authenticated_user", None)
    return dict(user) if user else None


def _start_session(user: dict) -> dict:
    """Start the workspace session for a signed-in account and return what the workspace shows."""
    privileged = account_manager.is_privileged(user)
    workspace_user = {k: v for k, v in user.items()
                      if k not in ("password", "password_hash", "token", "github_token")}
    workspace_user["role"] = "user"
    token = db.create_session_token(user["id"])
    db.set_active_session_token(token)
    if privileged:
        return workspace_user           # a server administrator: never saved on this device
    _save_token(token)
    try:
        account_manager.save_account(workspace_user, token)
    except Exception:
        pass
    return workspace_user


def _run_user_workspace(user: dict) -> dict:
    from commitmaster.user_dashboard import UserDashboard
    state = {"action": "exit", "next_user": None}

    def on_logout():
        _clear_token()
        try:
            account_manager.clear_active_account()
        except Exception:
            pass
        state["action"] = "logout"
        state["next_user"] = None

    def on_switch_account(switched_user: dict):
        state["action"] = "switch"
        state["next_user"] = switched_user

    dashboard = UserDashboard(user=user, on_logout=on_logout, on_switch_account=on_switch_account)
    dashboard.run()
    if getattr(dashboard, "next_action", None):
        state["action"] = dashboard.next_action
        state["next_user"] = getattr(dashboard, "next_user", None)
    return state


def _bootstrap() -> None:
    from commitmaster import windows_integration
    windows_integration.set_dpi_awareness()
    windows_integration.init_app_user_model_id()
    windows_integration.register_windows_app()

    # Builds before this one had an in-app administrator and could leave its session or quick
    # sign-in entry here. Clear those while the old role is still recorded; init_db then turns
    # the account into a standard one that signs in with its password like any other.
    try:
        account_manager.forget_privileged_sessions()
    except Exception:
        pass
    db.init_db()

    try:
        # A previous run may have died mid-commit/push. Record it; an interrupted push is
        # marked "uncertain" so it is never retried blindly.
        from commitmaster import git_ops
        from commitmaster.logger import get as _get_logger
        for item in git_ops.recover_interrupted_operations():
            _get_logger("app").warning(
                "Recovered interrupted %s in %s at stage '%s' (commit created: %s, push marked uncertain: %s)",
                item.get("kind"), item.get("repo"), item.get("stage"),
                item.get("commit_created"), item.get("push_marked_uncertain", False))
    except Exception:
        pass


def run_session_loop() -> None:
    """Sign-in, then the user workspace, until the app closes."""
    try:
        _bootstrap()
        _run_first_run_setup()
        current_user = _resume_saved_session()
        while True:
            if not current_user:
                current_user = _sign_in()
                if not current_user:
                    break  # window closed without signing in
            _auto_configure_ai_async()
            state = _run_user_workspace(_start_session(current_user))
            if state["action"] == "switch" and state["next_user"]:
                current_user = dict(state["next_user"])
            elif state["action"] == "logout":
                current_user = None
            else:
                break

    except Exception:
        import traceback
        err_msg = traceback.format_exc()
        try:
            from commitmaster.logger import get as _get_logger
            _get_logger("app").error("Start-up failed:\n%s", err_msg)
            root = ui_kit.new_root()
            root.withdraw()
            messagebox.showerror(
                "CommitMaster — Error",
                f"An unexpected error occurred while starting CommitMaster:\n\n{err_msg}",
                parent=root,
            )
            root.destroy()
        except Exception:
            pass
        raise


def launch_app():
    """The single CommitMaster entry point. Command-line arguments are ignored."""
    run_session_loop()


if __name__ == "__main__":
    launch_app()
