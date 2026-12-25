"""
CommitMaster — Path Resolution & Persistent Storage Management.
=================================================================
CommitMaster is one app with one data folder:

  %LOCALAPPDATA%\\CommitMaster

Older releases shipped separate admin and demo apps with their own folders
(CommitMaster-Admin, CommitMaster-Demo). Those folders are never read.

COMMITMASTER_DATA_DIR is a root; the app uses a CommitMaster child folder
inside it unless the path already ends in CommitMaster.

Persistent state is never read or written under PyInstaller's _MEIPASS.
"""
import os
import shutil
import sys

# Base workspace directory (the repository that contains this package).
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_WORKSPACE_DIR = os.path.dirname(_THIS_DIR)

# Copied once, and only into an empty user folder. Session tokens and admin
# secrets stay where they are.
_USER_COPY_FILES = (
    "commitmaster.db",
    "config.json",
    ".commitmaster_accounts.json",
    "commitmaster.log",
)


def get_app_dir() -> str:
    """
    Return the root application directory for read-only static assets (icons, images).
    In frozen PyInstaller mode, bundled assets may live in sys._MEIPASS.
    """
    return getattr(sys, "_MEIPASS", _WORKSPACE_DIR)


class DataDirectoryError(RuntimeError):
    """Raised when the data folder override points at a retired product folder."""


_RETIRED_FOLDERS = ("CommitMaster-Admin", "CommitMaster-Demo")
_OWN_FOLDER = "CommitMaster"


def resolve_data_dir(env_dir: str, own_name: str = _OWN_FOLDER) -> str:
    """Map an override root onto the app's folder. Retired product folders are refused."""
    base = os.path.basename(os.path.normpath(env_dir))
    if base in _RETIRED_FOLDERS:
        raise DataDirectoryError(f"{base} belonged to a retired app; CommitMaster will not use it.")
    if base == own_name:
        return os.path.normpath(env_dir)
    return os.path.normpath(os.path.join(env_dir, own_name))


def _copy_user_workspace_once(dest: str) -> None:
    """Copy the workspace database into an empty user folder. Never copies secrets."""
    if os.path.exists(os.path.join(dest, "commitmaster.db")):
        return
    workspace_db = os.path.join(_WORKSPACE_DIR, "commitmaster.db")
    if not os.path.isfile(workspace_db):
        return
    for fname in _USER_COPY_FILES:
        src = os.path.join(_WORKSPACE_DIR, fname)
        dst = os.path.join(dest, fname)
        if os.path.isfile(src) and not os.path.exists(dst):
            shutil.copy2(src, dst)


def get_data_dir() -> str:
    """
    Return the app's persistent data directory. Never returns _MEIPASS.
    """
    own_name = _OWN_FOLDER
    env_dir = os.getenv("COMMITMASTER_DATA_DIR", "").strip()
    if env_dir:
        dest = resolve_data_dir(env_dir, own_name)
        os.makedirs(dest, exist_ok=True)
        return dest

    local_app_data = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    dest = os.path.join(local_app_data, own_name)
    os.makedirs(dest, exist_ok=True)
    # Frozen and packaged builds start empty. Source runs may seed the user
    # folder once from a workspace database that predates the split.
    if not getattr(sys, "frozen", False):
        _copy_user_workspace_once(dest)
    return dest


def get_db_path() -> str:
    """Return absolute path to commitmaster.db."""
    return os.path.join(get_data_dir(), "commitmaster.db")


def get_accounts_path() -> str:
    """Return absolute path to .commitmaster_accounts.json."""
    return os.path.join(get_data_dir(), ".commitmaster_accounts.json")


def get_token_path() -> str:
    """Return absolute path to .session_token."""
    return os.path.join(get_data_dir(), ".session_token")


def get_admin_token_path() -> str:
    """Return absolute path to .admin_session."""
    return os.path.join(get_data_dir(), ".admin_session")


def get_config_path() -> str:
    """Return absolute path to config.json."""
    return os.path.join(get_data_dir(), "config.json")


def get_log_path() -> str:
    """Return absolute path to commitmaster.log."""
    return os.path.join(get_data_dir(), "commitmaster.log")


def get_avatars_dir() -> str:
    """Return absolute path to avatars directory."""
    d = os.path.join(get_data_dir(), "assets", "avatars")
    os.makedirs(d, exist_ok=True)
    return d
