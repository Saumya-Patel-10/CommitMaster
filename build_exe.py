"""Build the CommitMaster Windows program with PyInstaller.

    python build_exe.py        dist/CommitMaster-User.exe (one portable file) and dist/CommitMaster.zip

There is one app for everyone. The server, the admin terminal, databases, session files, keys,
avatars and config are never packaged; check_contents() fails the build if one is found.
build_msix.py uses the same function to make the Store package.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from typing import Iterable, List

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DIST_DIR = os.path.join(APP_DIR, "dist")
WORK_DIR = os.path.join(APP_DIR, "build")

FORBIDDEN = re.compile(
    r"(^|[\\/])(server|migrate_to_server|backup_server_db)(\.pyc?)?$"
    r"|(^|[\\/.])(admin_terminal|admin_console|admin_portal|admin_client)(\.pyc?)?$"
    r"|(^|[\\/])(\.session_token|\.admin_[a-z_]+|\.secret_key|\.server_secret_key|\.commitmaster_accounts\.json"
    r"|admin_terminal[a-z_]*\.jsonl?|config\.json|avatars|tests)([\\/]|$)"
    r"|commitmaster.*\.(db|db-wal|db-shm|log)$|(?<!certifi[\\/]cacert)\.(pfx|pem|key)$", re.I)

README_TXT = """CommitMaster {version}

1. Put CommitMaster.exe in any folder and double-click it.
2. It opens at the sign-in screen. Create an account, or sign in to yours.
3. Git for Windows must be installed: https://git-scm.com/download/win

Windows may show "Windows protected your PC", because this file is not signed by a
certificate authority. Choose "More info", then "Run anyway", only if you got the file
from a source you trust. The Microsoft Store version does not show this message.

Your accounts and settings stay on this PC, in %LOCALAPPDATA%\\CommitMaster.
To remove the app, delete CommitMaster.exe. Delete that folder too if you also want
to remove your accounts and settings.
"""


def app_version() -> str:
    with open(os.path.join(APP_DIR, "store_identity.json"), encoding="utf-8") as handle:
        return json.load(handle)["version"]


def check_contents(names: Iterable[str]) -> None:
    """Stop the build if anything private or administrative is inside the package."""
    bad: List[str] = sorted({n for n in names if FORBIDDEN.search(n)})
    if bad:
        raise SystemExit("[ERROR] These files must not be in the package: " + ", ".join(bad[:10]))


def bundled_names(exe_path: str) -> List[str]:
    """Every file and Python module inside a PyInstaller program."""
    from PyInstaller.archive.readers import CArchiveReader
    archive = CArchiveReader(exe_path)
    names = list(archive.toc)
    for name in archive.toc:
        if name.lower().endswith(".pyz"):
            names += list(archive.open_embedded_archive(name).toc)
    return names


def _version_file(folder: str) -> str:
    """version_info.txt with the version from store_identity.json, so the two cannot differ."""
    version = app_version()
    with open(os.path.join(APP_DIR, "version_info.txt"), encoding="utf-8") as handle:
        text = handle.read()
    text = re.sub(r"(filevers|prodvers)=\([\d, ]+\)", rf"\1=({', '.join(version.split('.'))})", text)
    text = re.sub(r"('(?:File|Product)Version', ')[\d.]+", rf"\g<1>{version}", text)
    path = os.path.join(folder, "version_info.txt")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def remove_tree(folder: str) -> None:
    """Delete one of this script's own output folders, including read-only files."""
    def writable(func, path, _error):
        os.chmod(path, stat.S_IWRITE)
        func(path)
    if os.path.exists(folder):
        try:
            shutil.rmtree(folder, onerror=writable)
        except OSError as error:
            raise SystemExit(f"[ERROR] {folder} is in use ({error}). Close CommitMaster and run this again.")


def _stage_assets(folder: str) -> str:
    """Copy the assets without per-user avatars, which are private data."""
    target = os.path.join(folder, "assets")
    shutil.copytree(os.path.join(APP_DIR, "assets"), target, ignore=shutil.ignore_patterns("avatars"))
    return target


def build_single(target_script: str, exe_name: str, description: str = "CommitMaster",
                 icon_file: str = "icon_user.ico", *, folder_build: bool = False) -> str:
    """Compile the app and return the path of the .exe (inside its own folder for folder_build)."""
    if subprocess.run([sys.executable, "-c", "import PyInstaller"], capture_output=True).returncode:
        raise SystemExit("[ERROR] PyInstaller is missing. Run: python -m pip install pyinstaller")
    work = os.path.join(WORK_DIR, "folder" if folder_build else "onefile")
    remove_tree(work)                         # always a fresh build
    os.makedirs(work)
    dist = os.path.join(work, "out") if folder_build else DIST_DIR
    print(f"[{description}] Building {exe_name}.exe, version {app_version()}...", flush=True)
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--log-level", "WARN",
        "--onedir" if folder_build else "--onefile", "--noconsole",
        "--name", exe_name, "--distpath", dist, "--workpath", work, "--specpath", work,
        "--add-data", f"{_stage_assets(work)};assets",
        "--icon", os.path.join(APP_DIR, icon_file),
        "--version-file", _version_file(work),
        "--collect-submodules", "commitmaster",
        "--hidden-import", "pystray._win32",
        "--hidden-import", "PIL.ImageTk",
        "--hidden-import", "plyer.platforms.win.notification",
        "--exclude-module", "server",
        "--exclude-module", "admin_terminal",
        "--exclude-module", "tests",
        "--exclude-module", "flask",
        os.path.join(APP_DIR, target_script),
    ]
    if subprocess.run(cmd, cwd=APP_DIR).returncode:
        raise SystemExit(f"[ERROR] {exe_name}.exe could not be built. Close CommitMaster if it is running and retry.")
    out = os.path.join(dist, exe_name, f"{exe_name}.exe") if folder_build else os.path.join(dist, f"{exe_name}.exe")
    names = bundled_names(out)
    if folder_build:
        for base, _dirs, files in os.walk(os.path.dirname(out)):
            names += [os.path.relpath(os.path.join(base, f), os.path.dirname(out)) for f in files]
    try:
        check_contents(names)
    except SystemExit:
        os.remove(out)                        # never leave a rejected program in dist
        raise
    print(f"[OK] {out}")
    return out


def make_zip(exe_path: str) -> str:
    path = os.path.join(DIST_DIR, "CommitMaster.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(exe_path, "CommitMaster.exe")
        archive.write(os.path.join(APP_DIR, "LICENSE.txt"), "LICENSE.txt")
        archive.writestr("README.txt", README_TXT.format(version=app_version()))
    print(f"[OK] {path}")
    return path


if __name__ == "__main__":
    make_zip(build_single("app.py", "CommitMaster-User"))
