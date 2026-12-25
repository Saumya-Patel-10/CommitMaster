"""Commit and push operations that refuse silent extras, hook bypass, and force push.

Outcomes for push are success, no_remote_update, failed, and uncertain.
An uncertain result is recorded and is not retried until the caller passes
acknowledge_uncertain=True. This module never puts a token on the git
command line.

Reliability notes (see docs/audit/git-hang-root-cause.md):

* every git child runs with stdin closed, prompts disabled, a wall-clock
  timeout, an optional idle timeout and cooperative cancellation, and the whole
  process tree is killed on abort (``git_runner.run_process``);
* mutating operations take a per-repository thread+process lock
  (``git_runner.RepoLock``), which fixes FINDING-GIT-01;
* the askpass helper is a portable ``#!/bin/sh`` script (``os.fchmod`` does not
  exist on Windows, which used to crash every token push);
* the remote is verified with the same credentials as the push, and after a
  timeout or cancellation the real remote state is checked before deciding
  between failed and uncertain;
* the remote-tracking ref is updated after a verified push so ahead/behind is
  correct in the UI.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Collection, Dict, Iterable, List, Optional, Sequence, Tuple

import threading

from commitmaster import action_gateway
from commitmaster.action_gateway import Approval, PermissionDenied
from commitmaster.git_runner import (
    OperationCancelled,
    RepoBusyError,
    RepoLock,
    hardened_env,
    redact,
    run_process,
)

OUTCOMES = ("success", "no_remote_update", "failed", "uncertain")

# Default time a caller waits for another operation on the same repo to finish.
LOCK_WAIT_SECONDS = 30.0


class GitError(Exception):
    pass


_CONFIRMED_FAILURE = (
    "connection refused",
    "could not resolve",
    "authentication failed",
    "permission denied",
    "repository not found",
    "rejected",
    "non-fast-forward",
    "failed to push",
    "src refspec",
)
_UNCERTAIN = (
    "timed out",
    "rpc failed",
    "hung up unexpectedly",
    "connection reset",
    "early eof",
    "empty reply from server",
    "ssl_error_syscall",
    "operation timed out",
)

# (reason code, substrings, advice shown to the user)
_FAILURE_REASONS: Tuple[Tuple[str, Tuple[str, ...], str], ...] = (
    ("auth", (
        "authentication failed", "terminal prompts disabled", "invalid username or token",
        "could not read username", "could not read password", "bad credentials",
        "requested url returned error: 401", "requested url returned error: 403",
        "permission to", "denied to", "support for password authentication was removed",
    ), "GitHub rejected the credentials. Reconnect the account in GitHub Accounts (the token may be expired, "
       "revoked, or missing the 'repo' permission). Your commit is saved locally."),
    ("not_found", ("repository not found", "requested url returned error: 404"),
     "The repository was not found or this account cannot see it. Check the remote URL and the selected account."),
    ("non_fast_forward", ("non-fast-forward", "fetch first", "tip of your current branch is behind",
                          "updates were rejected because the remote contains work"),
     "The remote branch has commits you do not have. Pull or fetch and merge, then push again. "
     "Nothing was overwritten and your local commit is safe."),
    ("too_large", ("gh001", "file size limit", "large files detected"),
     "GitHub refuses files over 100 MB, and one is in the commits being pushed. Take that file out of those commits "
     "(or track it with Git LFS), then push again. Nothing was uploaded and your commits are safe on this PC."),
    ("secret_blocked", ("push cannot contain secrets", "gitguardian", "secret-scanning/unblock-secret"),
     "GitHub found a password, key or token in the commits being pushed and blocked them. Remove it from those "
     "commits and replace the key at its provider. Nothing was uploaded."),
    ("protected_branch", ("protected branch", "gh006", "gh013", "repository rule violations"),
     "The branch is protected or a repository rule blocked the push. Push to another branch and open a pull request."),
    ("hook_rejected", ("pre-receive hook declined", "hook declined", "remote rejected"),
     "A server-side hook rejected the push. Read the remote message in the log."),
    ("no_upstream", ("has no upstream branch", "no configured push destination", "src refspec"),
     "The branch does not exist on the remote yet or no destination is configured."),
    ("network", ("could not resolve", "connection refused", "network is unreachable", "failed to connect",
                 "unable to access", "connection timed out", "no route to host"),
     "Could not reach the remote. Check the network or VPN and try again. Your commit is saved locally."),
)


class PushResult(tuple):
    """Unpacks as (ok, message). ok is True only for a confirmed remote update."""

    def __new__(cls, outcome: str, message: str, reason: str = ""):
        if outcome not in OUTCOMES:
            outcome = "failed"
        ok = outcome == "success"
        return tuple.__new__(cls, (ok, message))

    def __init__(self, outcome: str, message: str, reason: str = ""):
        self.outcome = outcome if outcome in OUTCOMES else "failed"
        self.message = message
        self.reason = reason


def classify_failure(text: str) -> Tuple[str, str]:
    """Return (reason, advice) for a failed git network operation."""
    blob = (text or "").lower()
    for reason, marks, advice in _FAILURE_REASONS:
        if any(mark in blob for mark in marks):
            return reason, advice
    return "unknown", ""


_PROGRESS_LINE = re.compile(
    r"^\s*(Enumerating objects|Counting objects|Compressing objects|Writing objects|Delta compression|"
    r"Total \d+|remote: (Compressing|Counting|Enumerating|Resolving deltas))", re.I)


def clean_output(text: str) -> str:
    """Drop progress chatter so only meaningful git messages reach the user."""
    kept = [ln for ln in (text or "").splitlines() if ln.strip() and not _PROGRESS_LINE.match(ln)]
    return "\n".join(kept).strip()


def start_failure(exc: OSError) -> str:
    """Why git could not be started. Windows reports an over-long command as "file not found" too."""
    if getattr(exc, "winerror", None) == 206:
        return "Too many files were passed to git in one command. Please report this as a CommitMaster bug."
    return "git was not found on PATH. Install Git for Windows first."


_RUN_FORBIDDEN = ("--no-verify", "--force", "--force-with-lease")


def _run(
    args: Sequence[str],
    cwd: Optional[str] = None,
    env: Optional[dict] = None,
    timeout: int = 60,
    *,
    cancel: Optional[threading.Event] = None,
    on_line: Optional[Callable[[str, str], None]] = None,
    idle_timeout: Optional[float] = None,
    stdin_data: Optional[bytes] = None,
):
    """Run git (or another command). Raises GitError for forbidden flags,
    subprocess.TimeoutExpired on timeout/idle hang, OperationCancelled on cancel."""
    if any(arg in _RUN_FORBIDDEN for arg in args):
        raise GitError("refusing hook bypass or force push")
    if args and args[0] == "git":
        try:
            push_at = args.index("push")
        except ValueError:
            push_at = -1
        if push_at >= 0 and any(arg == "-f" or str(arg).startswith("+") for arg in args[push_at + 1:]):
            raise GitError("refusing force push")
    try:
        result = run_process(
            args, cwd=cwd, env=hardened_env(env), timeout=timeout,
            idle_timeout=idle_timeout, cancel=cancel, on_line=on_line, stdin_data=stdin_data,
        )
    except FileNotFoundError as exc:
        raise GitError(start_failure(exc))
    if result.cancelled:
        raise OperationCancelled("Operation cancelled.")
    if result.timed_out or result.hung:
        exc = subprocess.TimeoutExpired(list(args), timeout, output=result.stdout, stderr=result.stderr)
        exc.hung = result.hung  # type: ignore[attr-defined]
        raise exc
    return result


def _repo_root(repo_path: str) -> str:
    result = _run(["git", "-C", repo_path, "rev-parse", "--show-toplevel"], timeout=20)
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or "not a git repository")
    return os.path.realpath(result.stdout.strip())


def normalize_files(repo_path: str, files: Iterable[str]) -> List[str]:
    root = _repo_root(repo_path)
    cleaned: List[str] = []
    folders: List[str] = []
    for raw in files:
        if raw is None or not str(raw).strip():
            raise GitError("refusing an empty path")
        rel = str(raw).replace("\\", "/").lstrip("/")
        if rel.startswith("../") or rel == ".." or "/../" in f"/{rel}/":
            raise GitError(f"refusing path outside the repository: {raw}")
        full = os.path.realpath(os.path.join(root, rel))
        if os.path.commonpath([root, full]) != root:
            raise GitError(f"refusing path outside the repository: {raw}")
        if os.path.isdir(full):
            folders.append(rel)
        cleaned.append(rel)
    if folders:
        # Fine when git tracks that exact path (a submodule, or a file replaced by a folder).
        tracked = set(_run(["git", "-C", repo_path, "ls-files", "-z", "--full-name"], timeout=60).stdout.split("\0"))
        tree = set(_run(["git", "-C", repo_path, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD"],
                        timeout=60).stdout.split("\0"))
        for rel in folders:
            if rel not in tracked and rel not in tree:
                raise GitError(f"refusing to add a directory ({rel}); name each file")
    if len(set(cleaned)) != len(cleaned):
        raise GitError("duplicate paths in the commit request")
    return cleaned


def _session_is_read_only() -> bool:
    return os.getenv("COMMITMASTER_SESSION_READ_ONLY", "").strip() in ("1", "true", "True")


# ── repository state helpers (read-only) ──────────────────────────────────────

def git_dir(repo_path: str) -> str:
    result = _run(["git", "-C", repo_path, "rev-parse", "--absolute-git-dir"], timeout=20)
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or "not a git repository")
    return os.path.normpath(result.stdout.strip())


def in_progress_operation(repo_path: str) -> Optional[str]:
    """Name of a merge/rebase/cherry-pick/revert that is half-done, if any."""
    gd = git_dir(repo_path)
    markers = (
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
        ("BISECT_LOG", "bisect"),
    )
    for name, label in markers:
        if os.path.exists(os.path.join(gd, name)):
            return label
    return None


def unmerged_files(repo_path: str) -> List[str]:
    result = _run(["git", "-C", repo_path, "-c", "core.quotepath=false", "diff", "--name-only", "--diff-filter=U"], timeout=30)
    return [ln.strip().strip('"') for ln in result.stdout.splitlines() if ln.strip()]


def head_branch(repo_path: str) -> Optional[str]:
    """Current branch name, or None when HEAD is detached."""
    result = _run(["git", "-C", repo_path, "symbolic-ref", "--quiet", "--short", "HEAD"], timeout=20)
    name = result.stdout.strip()
    return name if result.returncode == 0 and name else None


def local_sha(repo_path: str, ref: str = "HEAD") -> Optional[str]:
    result = _run(["git", "-C", repo_path, "rev-parse", "--verify", "--quiet", ref], timeout=20)
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and sha else None


# ── gateway requests ──────────────────────────────────────────────────────────

def commit_request(repo_path: str, files: Sequence[str], message: str, *, origin: str = "user") -> action_gateway.ActionRequest:
    """The exact request a commit is authorised against. Build approvals from this."""
    wanted = normalize_files(repo_path, files)
    return action_gateway.ActionRequest.build(
        "commit", os.path.realpath(repo_path),
        {"files": sorted(wanted), "message_sha256": action_gateway.text_digest((message or "").strip())},
        purpose="Create a commit from the selected files",
        risks=("Records the selected files' current contents in history",),
        origin=origin)


def push_request(repo_path: str, remote: str, branch: str, remote_url: str = "", *,
                 origin: str = "user") -> action_gateway.ActionRequest:
    return action_gateway.ActionRequest.build(
        "push", os.path.realpath(repo_path),
        {"remote": remote, "branch": branch, "url": _strip_credentials(remote_url)},
        purpose="Upload local commits to the remote branch",
        risks=("Commits become visible to everyone with access to the remote",),
        origin=origin)


def _strip_credentials(url: str) -> str:
    return re.sub(r"(?<=://)[^/@\s]+@", "", url or "")


def staged_secret_findings(repo_path: str, paths: Sequence[str], env: Optional[dict] = None) -> Dict[str, List[str]]:
    """Secret types that the *staged* version of each path would add to history ({} when clean).

    Reads the staged objects, so a file edited after the preview is judged as it would be
    committed. Fail-closed: if the scan itself fails, every path is reported.
    """
    from commitmaster import commit_core
    listed = _run(["git", "-C", repo_path, "ls-files", "-s", "-z"], env=env, timeout=60)
    if listed.returncode != 0:
        return {p: ["scan failed"] for p in paths}
    wanted, blobs = set(paths), {}
    for record in listed.stdout.split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            if path in wanted and not meta.startswith(commit_core.GITLINK):
                blobs[path] = meta.split()[1]
    return commit_core.introduced_secrets(repo_path, blobs, local_sha(repo_path, "HEAD"), env=env)


# ── commit ────────────────────────────────────────────────────────────────────

def series_request(repo_path: str, pairs: Sequence[Tuple[str, str]], *, origin: str = "user") -> action_gateway.ActionRequest:
    """The exact request a one-commit-per-file run is authorised against."""
    wanted = normalize_files(repo_path, [p for p, _ in pairs])
    messages = "\0".join(f"{p}\0{(m or '').strip()}" for p, m in sorted(zip(wanted, (m for _, m in pairs))))
    return action_gateway.ActionRequest.build(
        "commit", os.path.realpath(repo_path),
        {"files": sorted(wanted), "message_sha256": action_gateway.text_digest(messages), "separate": True},
        purpose=f"Create {len(wanted)} commits, one per selected file",
        risks=("Records the selected files' current contents in history",),
        origin=origin)


def _check_message(text: str) -> None:
    if not text:
        raise GitError("Commit refused: empty message.")
    if "--no-verify" in text:
        raise GitError("Commit refused.")


@contextlib.contextmanager
def _commit_job(repo_path: str, files: Sequence[str], build_request, *, confirmed: bool,
                approval: Optional[Approval], lock_timeout: float, cancel, on_stage, on_line):
    """Lock, authorise and stage. Yields (job, granted approval) for both commit styles."""
    from commitmaster import commit_core
    if not confirmed and approval is None:
        raise GitError("Commit refused until the exact file list is previewed and confirmed.")
    if _session_is_read_only():
        raise GitError("This session is read-only. Commit refused.")
    stage = on_stage or (lambda name, detail="": None)
    lock = RepoLock(repo_path, owner="commit", timeout=lock_timeout)
    try:
        lock.acquire()
    except RepoBusyError as exc:
        raise GitError(str(exc))
    job = None
    try:
        stage("preparing", "Validating the file list")
        root = _repo_root(repo_path)
        wanted = normalize_files(repo_path, files)
        if not wanted:
            raise GitError("Nothing to commit.")
        try:
            granted = action_gateway.authorize(build_request(), approval, confirmed=confirmed)
        except PermissionDenied as exc:
            raise GitError(str(exc))
        busy = in_progress_operation(repo_path)
        if busy in ("merge", "rebase", "cherry-pick", "revert"):
            raise GitError(f"A {busy} is in progress in this repository. Finish or abort it "
                           "before committing from CommitMaster.")
        job = commit_core.CommitJob(root, cancel=cancel, on_stage=stage, on_line=on_line)
        job.snapshot(wanted)
        yield job, granted
    except subprocess.TimeoutExpired as exc:
        kind = "stopped producing output" if getattr(exc, "hung", False) else "timed out"
        known = ("read-tree", "update-index", "commit", "fast-import", "ls-files", "diff-tree")
        sub = next((a for a in exc.cmd[1:] if a in known), "command")
        raise GitError(f"git {sub} {kind} while committing. A repository hook may be waiting for input. "
                       "Nothing was pushed and no work was discarded.")
    finally:
        if job is not None:
            job.close()
        lock.release()


def _refusals(job, granted, acknowledged: Collection[str]) -> Dict[str, str]:
    """{path: reason} for every selected file that must not be committed as it stands."""
    job.stage("checking", "Checking the staged snapshot for secrets")
    problems = dict(job.bad)
    problems.update(job.oversized())
    if "secrets" not in granted.overrides:
        allowed = set(acknowledged)
        for path, kinds in job.secrets().items():
            if path not in allowed:
                problems[path] = "possible secret: " + ", ".join(kinds)
    return problems


def commit_authorized(
    repo_path: str,
    files: Sequence[str],
    message: str,
    *,
    confirmed: bool = False,
    approval: Optional[Approval] = None,
    origin: str = "user",
    acknowledged_secret_paths: Collection[str] = (),
    cancel: Optional[threading.Event] = None,
    on_stage: Optional[Callable[[str, str], None]] = None,
    on_line: Optional[Callable[[str, str], None]] = None,
    lock_timeout: float = LOCK_WAIT_SECONDS,
) -> str:
    """Commit exactly the named files as one commit. All of them, or nothing.

    Every commit passes ``action_gateway.authorize`` (bound to the exact files and message)
    and a secret scan of the staged snapshot right before ``git commit``. A new secret blocks
    the commit unless the user acknowledged that path, or the approval carries the ``secrets``
    override. The GitError raised for blocked files has ``problems`` = {path: reason}.

    Concurrent callers on one repository are queued (up to ``lock_timeout`` seconds).
    """
    from commitmaster import commit_core
    text = (message or "").strip()
    if confirmed or approval is not None:
        _check_message(text)
    with _commit_job(repo_path, files, lambda: commit_request(repo_path, files, text, origin=origin),
                     confirmed=confirmed, approval=approval, lock_timeout=lock_timeout,
                     cancel=cancel, on_stage=on_stage, on_line=on_line) as (job, granted):
        problems = _refusals(job, granted, acknowledged_secret_paths)
        if problems:
            secret = any(why.startswith("possible secret") for why in problems.values())
            raise commit_core._blocked(
                ("Commit refused: possible secrets in the staged files: " if secret
                 else "Commit refused, these files cannot be committed: ")
                + commit_core._listing(problems)
                + ". Leave them out, fix them, or review and acknowledge the warning first.", problems)
        if not job.changed:
            job.sync_index()
            raise GitError("Nothing to commit: the selected files already match the last commit.")
        job.stage("committing", "Creating the commit (repository hooks run now)")
        job.commit_once(text)
        job.sync_index()
        summary = _run(["git", "-C", repo_path, "log", "-1", "--oneline"], timeout=30)
        return (summary.stdout or text).strip()


def commit_series_authorized(
    repo_path: str,
    pairs: Sequence[Tuple[str, str]],
    *,
    confirmed: bool = False,
    approval: Optional[Approval] = None,
    origin: str = "user",
    acknowledged_secret_paths: Collection[str] = (),
    cancel: Optional[threading.Event] = None,
    on_stage: Optional[Callable[[str, str], None]] = None,
    on_line: Optional[Callable[[str, str], None]] = None,
    lock_timeout: float = LOCK_WAIT_SECONDS,
) -> Tuple[List[Tuple[str, str]], Dict[str, str]]:
    """One commit per (path, message). Returns ([(path, sha)], {path: why it was left out}).

    Same rules as ``commit_authorized``, applied per file: a blocked file is left out and
    named, and the rest are committed.
    """
    pairs = [(p, (m or "").strip()) for p, m in pairs]
    if confirmed or approval is not None:
        for _path, text in pairs:
            _check_message(text)
    with _commit_job(repo_path, [p for p, _ in pairs], lambda: series_request(repo_path, pairs, origin=origin),
                     confirmed=confirmed, approval=approval, lock_timeout=lock_timeout,
                     cancel=cancel, on_stage=on_stage, on_line=on_line) as (job, granted):
        problems = _refusals(job, granted, acknowledged_secret_paths)
        job.drop(problems)
        done, failed = job.commit_series(list(zip(job.wanted, (m for _, m in pairs))))
        job.sync_index()
        problems.update(failed)
        return done, problems


# ── push ──────────────────────────────────────────────────────────────────────

def classify_push_result(returncode: int, stdout: str, stderr: str, before: Optional[str], after: Optional[str], timed_out: bool = False) -> PushResult:
    blob = f"{stdout}\n{stderr}".lower()
    if timed_out or any(mark in blob for mark in _UNCERTAIN):
        return PushResult("uncertain", "Push outcome is uncertain. It was not retried. Confirm the remote before trying again.", "uncertain")
    if returncode == 0 and before and after and before == after:
        return PushResult("no_remote_update", "Remote already had this commit. Nothing was updated.")
    if returncode == 0 and "everything up-to-date" in blob:
        return PushResult("no_remote_update", "Remote already had this commit. Nothing was updated.")
    if returncode == 0 and (not before or not after or before != after):
        return PushResult("success", (clean_output(stdout) or clean_output(stderr) or "Push completed.").strip())
    if any(mark in blob for mark in _CONFIRMED_FAILURE) or returncode != 0:
        detail = clean_output(stderr) or clean_output(stdout) or "git push failed"
        reason, advice = classify_failure(f"{stdout}\n{stderr}")
        if advice:
            detail = f"{detail}\n\n{advice}"
        return PushResult("failed", detail, reason)
    return PushResult("uncertain", "Push outcome is uncertain. It was not retried.", "uncertain")


def _ledger_path() -> str:
    override = os.getenv("COMMITMASTER_PUSH_LEDGER", "").strip()
    if override:
        return override
    from commitmaster import paths
    return os.path.join(paths.get_data_dir(), ".push_uncertain.json")


def _ledger_key(repo_path: str, branch: str) -> str:
    return f"{os.path.realpath(repo_path)}|{branch}"


def _read_ledger() -> Dict[str, str]:
    path = _ledger_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_ledger(data: Dict[str, str]) -> None:
    """Atomic write so a crash mid-write cannot corrupt the ledger."""
    path = _ledger_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ledger-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def mark_uncertain(repo_path: str, branch: str, detail: str) -> None:
    data = _read_ledger()
    data[_ledger_key(repo_path, branch)] = detail
    _write_ledger(data)


def clear_uncertain(repo_path: str, branch: str) -> None:
    data = _read_ledger()
    data.pop(_ledger_key(repo_path, branch), None)
    _write_ledger(data)


def has_uncertain(repo_path: str, branch: str) -> bool:
    return _ledger_key(repo_path, branch) in _read_ledger()


def _auth_env(token: str = "", username: str = "") -> Tuple[dict, str]:
    """Environment for a network git command. Returns (env, askpass_path)."""
    env = hardened_env()
    askpass = ""
    if token:
        askpass = _askpass_script()
        env["GIT_ASKPASS"] = askpass
        env["SSH_ASKPASS"] = askpass
        env["CM_GIT_USERNAME"] = username or "x-access-token"
        env["CM_GIT_TOKEN"] = token
    return env, askpass


def _remote_sha(remote_url: str, branch: str, env: Optional[dict] = None, timeout: int = 20,
                cancel: Optional[threading.Event] = None, credential_helper_off: bool = False) -> Optional[str]:
    """SHA of refs/heads/<branch> on the remote.

    Tri-state: a SHA string; ``""`` when the remote was reached and the branch does not exist
    yet; ``None`` when the remote could not be queried (offline, auth, timeout). The difference
    matters after an aborted push: "" proves nothing was received, None proves nothing.
    """
    cmd = ["git"]
    if credential_helper_off:
        cmd += ["-c", "credential.helper="]
    cmd += ["ls-remote", remote_url, f"refs/heads/{branch}"]
    try:
        result = _run(cmd, env=env, timeout=timeout, cancel=cancel)
    except (OSError, subprocess.TimeoutExpired, GitError, OperationCancelled):
        return None
    if result.returncode != 0:
        return None
    line = result.stdout.strip().splitlines()
    if not line or not line[0].strip():
        return ""
    return line[0].split()[0]


_ASKPASS_SH = (
    "#!/bin/sh\n"
    "# CommitMaster one-shot askpass helper. Secrets arrive through the environment only.\n"
    "case \"$1\" in\n"
    "  *sername*) printf '%s' \"$CM_GIT_USERNAME\" ;;\n"
    "  *) printf '%s' \"$CM_GIT_TOKEN\" ;;\n"
    "esac\n"
)


def _askpass_script() -> str:
    """Create a private, executable askpass helper (works on Windows and POSIX).

    Git for Windows runs ``#!/bin/sh`` scripts through its bundled sh, so the same
    helper works everywhere. ``os.fchmod`` is POSIX-only and must not be used.
    """
    fd, path = tempfile.mkstemp(prefix="cm-askpass-", suffix=".sh")
    with os.fdopen(fd, "wb") as handle:
        handle.write(_ASKPASS_SH.encode("ascii"))          # LF endings, no BOM
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path.replace("\\", "/") if os.name == "nt" else path


def _sync_tracking_ref(repo_path: str, remote_name: str, branch: str, sha: str) -> None:
    """Mirror what ``git push`` does: update refs/remotes/<remote>/<branch>.

    Pushing to a URL (used for token auth) leaves the tracking ref stale, which made
    pushed commits look "unpushed" forever. Only runs for a configured remote name and
    only for a commit that exists locally.
    """
    if not remote_name or not sha:
        return
    try:
        have = _run(["git", "-C", repo_path, "remote", "get-url", remote_name], timeout=15)
        if have.returncode != 0:
            return
        if _run(["git", "-C", repo_path, "cat-file", "-e", f"{sha}^{{commit}}"], timeout=15).returncode != 0:
            return
        _run(["git", "-C", repo_path, "update-ref", f"refs/remotes/{remote_name}/{branch}", sha], timeout=15)
        up = _run(["git", "-C", repo_path, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}"], timeout=15)
        if up.returncode != 0:
            _run(["git", "-C", repo_path, "branch", f"--set-upstream-to={remote_name}/{branch}", branch], timeout=15)
    except (OSError, subprocess.TimeoutExpired, GitError, OperationCancelled):
        pass


def push_authorized(
    repo_path: str,
    remote: str,
    branch: str,
    *,
    confirmed: bool = False,
    username: str = "",
    token: str = "",
    remote_url: str = "",
    acknowledge_uncertain: bool = False,
    approval: Optional[Approval] = None,
    origin: str = "user",
    timeout: int = 3600,            # a push that stops moving is ended by idle_timeout instead
    remote_name: str = "",
    cancel: Optional[threading.Event] = None,
    on_stage: Optional[Callable[[str, str], None]] = None,
    on_line: Optional[Callable[[str, str], None]] = None,
    idle_timeout: Optional[float] = 90,
    lock_timeout: float = LOCK_WAIT_SECONDS,
) -> PushResult:
    if not confirmed and approval is None:
        return PushResult("failed", "Push refused until the remote and branch are previewed and confirmed.", "not_confirmed")
    try:
        action_gateway.authorize(push_request(repo_path, remote, branch, remote_url, origin=origin),
                                 approval, confirmed=confirmed)
    except PermissionDenied as exc:
        return PushResult("failed", str(exc), "not_confirmed")
    if _session_is_read_only():
        return PushResult("failed", "This session is read-only. Push refused.", "read_only")
    if not branch or branch == "HEAD":
        return PushResult(
            "failed",
            "HEAD is detached, so there is no branch to push. Create or switch to a branch first "
            "(for example: git switch -c my-branch). Your commits are not lost.",
            "detached_head",
        )
    if has_uncertain(repo_path, branch) and not acknowledge_uncertain:
        return PushResult(
            "uncertain",
            "A previous push to this branch had an uncertain outcome. Not retrying automatically.",
            "uncertain",
        )

    stage = on_stage or (lambda name, detail="": None)
    secrets = [token] if token else []
    safe_line = None
    if on_line:
        def safe_line(stream: str, line: str, _cb=on_line, _s=secrets) -> None:   # noqa: E306
            _cb(stream, redact(line, _s))

    try:
        lock = RepoLock(repo_path, owner="push", timeout=lock_timeout)
        lock.acquire()
    except RepoBusyError as exc:
        return PushResult("failed", str(exc), "busy")

    askpass = ""
    try:
        if acknowledge_uncertain:
            clear_uncertain(repo_path, branch)

        target = remote_url or remote
        env, askpass = _auth_env(token, username)
        helper_off = bool(token)
        stage("authenticating", "Using the selected GitHub account" if token else "Using the system credential helper")
        stage("connecting", "Reading the remote branch state")
        before = _remote_sha(target, branch, env=env, cancel=cancel, credential_helper_off=helper_off) if target else None
        pushed_sha = local_sha(repo_path, f"refs/heads/{branch}")
        if pushed_sha is None:
            return PushResult("failed", f"Local branch '{branch}' does not exist, nothing to push.", "no_branch")

        command = ["git", "-C", repo_path]
        if helper_off:
            command += ["-c", "credential.helper="]
        command += ["push", "--progress", remote, branch]

        stage("uploading", f"Pushing {branch}")
        timed_out = hung = False
        try:
            result = _run(command, env=env, timeout=timeout, cancel=cancel, on_line=safe_line, idle_timeout=idle_timeout)
            stdout, stderr, code = result.stdout, result.stderr, result.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            hung = bool(getattr(exc, "hung", False))
            stdout, stderr, code = "", "timed out", 1
        except OperationCancelled:
            stage("verifying", "Cancelled; checking what the remote actually received")
            after = _remote_sha(target, branch, env=env, credential_helper_off=helper_off) if target else None
            return _after_abort(repo_path, branch, before, after, pushed_sha, "cancelled", remote_name)
        except GitError as exc:
            return PushResult("failed", str(exc), "refused")

        stdout, stderr = redact(stdout, secrets), redact(stderr, secrets)

        stage("verifying", "Confirming the remote branch")
        after = _remote_sha(target, branch, env=env, credential_helper_off=helper_off) if target else None
        if timed_out:
            return _after_abort(repo_path, branch, before, after, pushed_sha, "stalled" if hung else "timeout", remote_name)

        outcome = classify_push_result(code, stdout, stderr, before or None, after or None)
        if outcome.outcome == "success" and after is not None and after != pushed_sha:
            # git said OK but the remote head is not our commit: do not claim success.
            outcome = PushResult(
                "uncertain",
                "Git reported success but the remote branch does not point at your commit. "
                "Check GitHub before pushing again.", "verify_mismatch")
        if outcome.outcome == "uncertain":
            mark_uncertain(repo_path, branch, outcome.message)
        elif outcome.outcome in ("success", "no_remote_update"):
            clear_uncertain(repo_path, branch)
            _sync_tracking_ref(repo_path, remote_name, branch, after or pushed_sha)
        return outcome
    finally:
        if askpass:
            try:
                os.remove(askpass)
            except OSError:
                pass
        lock.release()


def _after_abort(repo_path: str, branch: str, before: Optional[str], after: Optional[str],
                 pushed_sha: Optional[str], why: str, remote_name: str) -> PushResult:
    """Decide the true outcome after a timeout/stall/cancel by looking at the remote."""
    label = {"cancelled": "cancelled", "timeout": "timed out", "stalled": "stopped responding"}[why]
    if after and pushed_sha and after == pushed_sha:
        clear_uncertain(repo_path, branch)
        _sync_tracking_ref(repo_path, remote_name, branch, after)
        if before == after:
            return PushResult("no_remote_update", "Remote already had this commit. Nothing was updated.")
        return PushResult("success", f"The push was {label}, but the remote already has your commit.", "verified_after_abort")
    if after is not None and before is not None and after == before:
        return PushResult(
            "failed",
            f"The push {label}. The remote was checked and did not receive your commit. "
            "Your local commit is safe; you can push again.", why)
    message = (
        f"The push {label} and the remote state could not be verified. It was not retried. "
        "Check the repository on GitHub before pushing again."
    )
    mark_uncertain(repo_path, branch, message)
    return PushResult("uncertain", message, why)
