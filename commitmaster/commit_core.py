"""Batch commit engine: turn a confirmed file list into one commit, or one commit per file.

Built for thousands of files in one go:

* file lists reach git through stdin, never the command line. Windows caps a command line at
  32K characters, which used to break large commits with a misleading "git was not found";
* files are hashed once, in an isolated index, whatever the number of commits;
* short-lived "Permission denied" errors (virus scanners and editors holding a file for a
  moment) are retried, and a file that really cannot be read is isolated and named;
* per-file commits are written by one ``git fast-import`` into a temporary ref and published
  with a single compare-and-swap of HEAD: either every commit appears or none does. When the
  repository has commit hooks or signs commits, real ``git commit`` runs per file instead, so
  hooks and signatures are never bypassed;
* the user's own index is then updated from what was really committed, so committed files
  leave the pending list and edits made meanwhile stay pending.

Callers go through ``git_safety.commit_authorized`` / ``commit_series_authorized``, which own
the confirmation, gateway and locking rules.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Callable, Collection, Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

from commitmaster.git_runner import OperationCancelled, hardened_env

GITLINK = "160000"
GITHUB_FILE_LIMIT = 100 * 1024 * 1024
STAGE_TIMEOUT = 1800
SCAN_BYTES = 2 * 1024 * 1024            # each blob is scanned up to this many bytes
_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0)
_MAX_CONSECUTIVE_FAILURES = 5
_COMMIT_HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg", "post-commit")

_TRANSIENT = (
    "permission denied", "unable to write", "failed to insert into database", "resource busy",
    "being used by another process", "unable to create temporary", "index.lock", "cannot lock ref",
    "unable to lock", "text file busy",
)


class Entry(NamedTuple):
    mode: str
    sha: str


def _safety():
    from commitmaster import git_safety
    return git_safety


def _blocked(message: str, problems: Dict[str, str]):
    """GitError that also carries {path: reason} so the UI can offer to leave those files out."""
    error = _safety().GitError(message)
    error.problems = dict(problems)         # type: ignore[attr-defined]
    return error


def _listing(problems: Dict[str, str], limit: int = 8) -> str:
    items = [f"{p} ({why})" for p, why in sorted(problems.items())[:limit]]
    more = len(problems) - len(items)
    return "; ".join(items) + (f"; and {more} more" if more > 0 else "")


def is_transient(text: str) -> bool:
    low = (text or "").lower()
    return any(mark in low for mark in _TRANSIENT)


def _pause(seconds: float, cancel: Optional[threading.Event]) -> None:
    if cancel is not None:
        if cancel.wait(seconds):
            raise OperationCancelled("Operation cancelled.")
    else:
        time.sleep(seconds)


class CommitJob:
    """One locked, confirmed commit run on one repository."""

    def __init__(self, repo: str, *, cancel: Optional[threading.Event] = None,
                 on_stage: Optional[Callable[[str, str], None]] = None,
                 on_line: Optional[Callable[[str, str], None]] = None) -> None:
        self.repo, self.cancel = repo, cancel
        self.stage = on_stage or (lambda name, detail="": None)
        self.on_line = on_line
        self.tmp = tempfile.mkdtemp(prefix="cm-index-")
        self.env = hardened_env()
        self.env["GIT_INDEX_FILE"] = os.path.join(self.tmp, "index")
        self.head: Optional[str] = _safety().local_sha(repo, "HEAD")
        self.wanted: List[str] = []
        self.staged: Dict[str, Entry] = {}               # everything in the isolated index
        self.changed: Dict[str, Optional[Entry]] = {}    # path -> new entry, None when deleted
        self.bad: Dict[str, str] = {}                    # path -> why git could not take it
        self.dropped: Set[str] = set()                   # selected, but refused by a check

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ── plumbing ──────────────────────────────────────────────────────────────
    def git(self, *args: str, data: Optional[bytes] = None, real_index: bool = False,
            timeout: float = 120, idle_timeout: Optional[float] = None, stream: bool = False,
            cancellable: bool = True):
        return _safety()._run(
            ["git", "-C", self.repo, *args], env=None if real_index else self.env, timeout=timeout,
            cancel=self.cancel if cancellable else None, on_line=self.on_line if stream else None,
            idle_timeout=idle_timeout, stdin_data=data)

    def need(self, *args: str, **kw) -> str:
        """Run git and raise GitError on failure, retrying a momentarily locked file."""
        for delay in (*_RETRY_DELAYS, None):
            result = self.git(*args, **kw)
            if result.returncode == 0:
                return result.stdout
            detail = _safety().clean_output(result.stderr or result.stdout) or f"git {args[0]} failed"
            if delay is None or not is_transient(detail):
                raise _safety().GitError(detail)
            _pause(delay, self.cancel)
        raise AssertionError("unreachable")

    def say(self, message: str) -> None:
        if self.on_line:
            self.on_line("stdout", message)

    def progress(self, label: str, done: int, total: int) -> None:
        if self.on_line and total:
            self.on_line("stderr", f"{label}: {done * 100 // total:3d}% ({done}/{total})")

    # ── staging ───────────────────────────────────────────────────────────────
    def snapshot(self, wanted: Sequence[str]) -> None:
        """Hash the selected files into the isolated index and work out what really changed."""
        self.wanted = list(wanted)
        self.stage("staging", f"Staging {len(self.wanted)} selected file(s) in an isolated index")
        self.need("read-tree", self.head) if self.head else self.need("read-tree", "--empty")
        base = self._read_index()

        ignored = self._ignored(self.wanted)
        adds: List[str] = []
        removes: List[str] = []
        for path in self.wanted:
            if path in ignored:
                # Tracked in the last commit, but taken out of tracking and ignored since
                # ("git rm --cached"): commit the removal and leave the file on disk.
                if path in base:
                    removes.append(path)
                else:
                    self.bad[path] = "ignored by .gitignore"
                continue
            full = os.path.join(self.repo, *path.split("/"))
            if not os.path.lexists(full):
                removes.append(path)
            elif os.path.isdir(full) and not os.path.islink(full) and not os.path.exists(os.path.join(full, ".git")):
                removes.append(path)                     # a folder now stands where the file was
            else:
                adds.append(path)
        # Deletions first, so "file replaced by a folder" does not collide with itself.
        self._write_entries({p: None for p in removes if p in base}, real_index=False)
        self._add(adds)

        self.staged = self._read_index()
        self.changed = {}
        for path in set(base) | set(self.staged):
            if base.get(path) != self.staged.get(path):
                self.changed[path] = self.staged.get(path)
        extra = sorted(set(self.changed) - set(self.wanted))
        if extra:
            raise _safety().GitError(
                "Commit refused because the staged set did not match the preview. "
                f"extra={extra[:20]}")

    def _read_index(self) -> Dict[str, Entry]:
        out: Dict[str, Entry] = {}
        for record in self.need("ls-files", "-s", "-z").split("\0"):
            if record:
                meta, path = record.split("\t", 1)
                mode, sha, _stage = meta.split()
                out[path] = Entry(mode, sha)
        return out

    def _ignored(self, paths: Sequence[str]) -> Set[str]:
        """Ignored paths that are not tracked. Uses the user's real index to know what is tracked."""
        if not paths:
            return set()
        result = self.git("check-ignore", "-z", "--stdin", data=_nul(paths), real_index=True)
        return {p for p in result.stdout.split("\0") if p} if result.returncode == 0 else set()

    def _add(self, paths: List[str]) -> None:
        """Hash and stage ``paths``. Files git cannot read end up in ``self.bad``."""
        if not paths:
            return
        args = ("update-index", "--add", "--replace", "-z", "--stdin")
        for delay in (*_RETRY_DELAYS, None):
            result = self.git(*args, data=_nul(paths), timeout=STAGE_TIMEOUT)
            if result.returncode == 0:
                return
            detail = result.stderr or result.stdout
            if delay is None or not is_transient(detail):
                break
            # Objects written so far are kept by git, so every retry gets further.
            _pause(delay, self.cancel)
        if len(paths) == 1:
            lines = [ln for ln in detail.splitlines() if ln.strip()]
            why = lines[0].split(": ", 1)[-1] if lines else "git could not read this file"
            self.bad[paths[0]] = why.replace("'", "").strip()[:160]
            return
        middle = len(paths) // 2
        self._add(paths[:middle])
        self._add(paths[middle:])

    def _write_entries(self, entries: Dict[str, Optional[Entry]], *, real_index: bool,
                       cancellable: bool = True) -> None:
        if not entries:
            return
        zero = "0" * (len(self.head) if self.head else 40)
        lines = [f"0 {zero}\t{p}" for p, e in entries.items() if e is None]
        lines += [f"{e.mode} {e.sha}\t{p}" for p, e in entries.items() if e is not None]
        self.need("update-index", "--add", "--replace", "-z", "--index-info",
                  data=_nul(lines), real_index=real_index, cancellable=cancellable)

    # ── checks on the staged snapshot ─────────────────────────────────────────
    def drop(self, paths: Collection[str]) -> None:
        self.dropped.update(paths)
        for path in paths:
            self.changed.pop(path, None)

    def oversized(self) -> Dict[str, str]:
        """Files GitHub is known to refuse. Committing one would make the branch unpushable."""
        urls = self.git("config", "--get-regexp", r"^remote\..*\.url$", real_index=True).stdout.lower()
        blobs = {p: e for p, e in self.changed.items() if e and e.mode != GITLINK}
        if "github.com" not in urls or not blobs:
            return {}
        out = self.need("cat-file", "--batch-check=%(objectname) %(objectsize)",
                        data="".join(f"{e.sha}\n" for e in blobs.values()).encode())
        sizes = dict(line.split() for line in out.splitlines() if len(line.split()) == 2 and line.split()[1].isdigit())
        return {p: "over GitHub's 100 MB file limit" for p, e in blobs.items()
                if int(sizes.get(e.sha, 0)) > GITHUB_FILE_LIMIT}

    def secrets(self) -> Dict[str, List[str]]:
        """Secret types that these changes introduce, per file. Fail-closed."""
        blobs = {p: e.sha for p, e in self.changed.items() if e and e.mode != GITLINK}
        return introduced_secrets(self.repo, blobs, self.head, env=self.env, cancel=self.cancel,
                                  progress=lambda i, n: self.progress("Checking files", i, n))

    # ── writing commits ───────────────────────────────────────────────────────
    def commit_once(self, message: str) -> str:
        """One commit holding the whole snapshot, through ``git commit`` so hooks and signing run."""
        before = _safety().local_sha(self.repo, "HEAD")
        for delay in (*_RETRY_DELAYS, None):
            result = self.git("commit", "-F", "-", data=(message.strip() + "\n").encode("utf-8"),
                              timeout=STAGE_TIMEOUT, idle_timeout=300, stream=True)
            if result.returncode == 0:
                return _safety().local_sha(self.repo, "HEAD") or ""
            detail = _safety().clean_output(result.stderr or result.stdout) or "git commit failed"
            if delay is None or not is_transient(detail) or _safety().local_sha(self.repo, "HEAD") != before:
                raise _safety().GitError(detail)
            _pause(delay, self.cancel)
        raise AssertionError("unreachable")

    def needs_real_commits(self) -> bool:
        """True when hooks or signing must run, so commits cannot be written in bulk."""
        cfg = self.git("config", "--type=bool", "--get", "commit.gpgsign", real_index=True)
        if cfg.stdout.strip() == "true":
            return True
        if self.git("config", "--get-regexp", r"^hook\.", real_index=True).stdout.strip():
            return True
        hooks = self.git("rev-parse", "--git-path", "hooks", real_index=True).stdout.strip()
        hooks = hooks if os.path.isabs(hooks) else os.path.join(self.repo, hooks)
        for name in _COMMIT_HOOKS:
            path = os.path.join(hooks, name)
            if not os.path.isfile(path):
                continue
            if name == "post-commit" and _is_lfs_hook(path):
                continue                                 # only refreshes file locks; nothing to enforce
            if os.name == "nt" or os.access(path, os.X_OK):
                return True
        return False

    def commit_series(self, pairs: Sequence[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], Dict[str, str]]:
        """One commit per (path, message). Returns ([(path, sha)], {path: failure})."""
        todo = [(p, m) for p, m in pairs if p in self.changed]
        if not todo:
            return [], {}
        if self.needs_real_commits():
            return self._series_with_hooks(todo)
        return self._series_bulk(todo), {}

    def _series_bulk(self, todo: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
        author = self.need("var", "GIT_AUTHOR_IDENT").strip()
        committer = self.need("var", "GIT_COMMITTER_IDENT").strip()
        ref = f"refs/commitmaster/batch-{uuid.uuid4().hex}"
        marks = os.path.join(self.tmp, "marks")
        out: List[bytes] = [b"feature done\n"]
        for number, (path, message) in enumerate(todo, start=1):
            text = (message.strip() + "\n").encode("utf-8")
            entry = self.changed[path]
            name = _quote(path)
            change = f"M {entry.mode} {entry.sha} {name}\n" if entry else f"D {name}\n"
            parent = f"from {self.head}\n" if number == 1 and self.head else ""
            out.append((f"commit {ref}\nmark :{number}\nauthor {author}\ncommitter {committer}\n"
                        f"data {len(text)}\n").encode("utf-8")
                       + text + parent.encode() + change.encode("utf-8") + b"\n")
        out.append(b"done\n")
        self.stage("committing", f"Creating {len(todo)} commits")
        try:
            self.need("fast-import", "--quiet", "--done", f"--export-marks={marks}",
                      data=b"".join(out), timeout=STAGE_TIMEOUT)
            with open(marks, "r", encoding="ascii") as handle:
                shas = dict(line.split() for line in handle if line.strip())
            tip = shas[f":{len(todo)}"]
            if self.cancel is not None and self.cancel.is_set():
                raise OperationCancelled("Operation cancelled.")
            # Publishes all commits at once, and only if HEAD is still where we started.
            self.need("update-ref", "-m", f"commit: {len(todo)} files committed separately",
                      "HEAD", tip, self.head or "0" * len(tip), cancellable=False)
        finally:
            self.git("update-ref", "-d", ref, cancellable=False)
        return [(path, shas[f":{number}"]) for number, (path, _m) in enumerate(todo, start=1)]

    def _series_with_hooks(self, todo: Sequence[Tuple[str, str]]) -> Tuple[List[Tuple[str, str]], Dict[str, str]]:
        self.stage("committing", f"Creating {len(todo)} commits (repository hooks run for each one)")
        self.need("read-tree", self.head) if self.head else self.need("read-tree", "--empty")
        base = self._read_index()
        done: List[Tuple[str, str]] = []
        failed: Dict[str, str] = {}
        streak = 0
        for number, (path, message) in enumerate(todo, start=1):
            self.progress("Creating commits", number - 1, len(todo))
            try:
                self._write_entries({path: self.changed[path]}, real_index=False)
                done.append((path, self.commit_once(message)))
                streak = 0
            except OperationCancelled:
                failed[path] = "cancelled"
                break
            except (_safety().GitError, subprocess.TimeoutExpired) as exc:
                failed[path] = "a repository hook did not finish" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                streak += 1
                if streak >= _MAX_CONSECUTIVE_FAILURES:
                    for later, _m in todo[number:]:
                        failed[later] = f"not tried after {streak} failures in a row"
                    break
                self._write_entries({path: base.get(path)}, real_index=False)
        self.progress("Creating commits", len(done), len(todo))
        return done, failed

    # ── the user's own index ──────────────────────────────────────────────────
    def sync_index(self) -> str:
        """Make the real index match what was committed. Returns a warning, or "" when fine.

        Uses the committed tree, not the working files, so an edit saved while the commit ran
        stays visible as a pending change.
        """
        now = _safety().local_sha(self.repo, "HEAD")
        entries: Dict[str, Optional[Entry]] = {}
        try:
            if now and now != self.head:
                if self.head:
                    raw = self.need("diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-commit-id",
                                    self.head, now, cancellable=False).split("\0")
                    for meta, path in zip(raw[0::2], raw[1::2]):
                        _old, mode, _osha, sha, status = meta.lstrip(":").split()
                        entries[path] = None if status == "D" else Entry(mode, sha)
                else:
                    for record in self.need("ls-tree", "-r", "-z", now, cancellable=False).split("\0"):
                        if record:
                            meta, path = record.split("\t", 1)
                            mode, _kind, sha = meta.split()
                            entries[path] = Entry(mode, sha)
            # Selected files that already matched the last commit: clear their leftover staging.
            for path in self.wanted:
                if path not in entries and path not in self.bad and path not in self.changed \
                        and path not in self.dropped:
                    entries[path] = self.staged.get(path)
            self._write_entries(entries, real_index=True, cancellable=False)
            self.git("update-index", "-q", "--refresh", real_index=True, timeout=300, cancellable=False)
            return ""
        except (_safety().GitError, subprocess.TimeoutExpired) as exc:
            note = ("The commit was saved, but the staging area could not be refreshed because another program "
                    f"is using it. Press Refresh in a moment. ({str(exc)[:160]})")
            self.say(note)
            return note


# ── secret scanning ───────────────────────────────────────────────────────────

def _read_blobs(repo: str, specs: Sequence[str], env: Optional[dict], cancel: Optional[threading.Event]):
    """Yield (spec, first SCAN_BYTES bytes or None when missing) for each object, streaming."""
    proc = subprocess.Popen(
        ["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, env=env or hardened_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    watchdog = threading.Timer(STAGE_TIMEOUT, proc.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        for spec in specs:
            if cancel is not None and cancel.is_set():
                raise OperationCancelled("Operation cancelled.")
            proc.stdin.write(spec.encode("utf-8") + b"\n")
            proc.stdin.flush()
            header = proc.stdout.readline().rstrip(b"\n")
            if not header:
                raise OSError("git cat-file stopped early")
            if header.endswith(b" missing"):
                yield spec, None
                continue
            size = int(header.split()[-1])
            head = proc.stdout.read(min(size, SCAN_BYTES))
            left = size - len(head) + 1                  # plus the newline after each object
            while left > 0:
                skipped = proc.stdout.read(min(left, 1 << 20))
                if not skipped:
                    raise OSError("git cat-file stopped early")
                left -= len(skipped)
            yield spec, head
    finally:
        watchdog.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.kill()
        proc.stdout.close()
        proc.wait(timeout=10)


def _secrets_in(blob: Optional[bytes]) -> Set[Tuple[str, str]]:
    from commitmaster.file_inspector import secret_matches
    if not blob or b"\0" in blob[:8192]:
        return set()
    return secret_matches(blob[:SCAN_BYTES].decode("utf-8", errors="replace"))


def _minus_committed(repo: str, found: Dict[str, Set[Tuple[str, str]]], head: Optional[str],
                     env: Optional[dict], cancel) -> Dict[str, List[str]]:
    """Drop secrets that the last commit already contains; report only the types, never values."""
    if found and head:
        specs = {f"{head}:{p}": p for p in found}
        for spec, blob in _read_blobs(repo, list(specs), env, cancel):
            found[specs[spec]] -= _secrets_in(blob)
    return {p: sorted({kind for kind, _v in hits}) for p, hits in found.items() if hits}


def introduced_secrets(repo: str, blobs: Dict[str, str], head: Optional[str], *, env: Optional[dict] = None,
                       cancel: Optional[threading.Event] = None,
                       progress: Optional[Callable[[int, int], None]] = None) -> Dict[str, List[str]]:
    """Secret types in ``{path: object}`` that ``head`` does not already contain. Fail-closed."""
    if not blobs:
        return {}
    by_sha: Dict[str, List[str]] = {}
    for path, sha in blobs.items():
        by_sha.setdefault(sha, []).append(path)
    try:
        found: Dict[str, Set[Tuple[str, str]]] = {}
        for number, (sha, blob) in enumerate(_read_blobs(repo, list(by_sha), env, cancel), start=1):
            if blob is None:
                raise OSError("a staged object is missing")
            hits = _secrets_in(blob)
            for path in by_sha[sha] if hits else ():
                found[path] = set(hits)
            if progress and (number % 50 == 0 or number == len(by_sha)):
                progress(number, len(by_sha))
        return _minus_committed(repo, found, head, env, cancel)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {p: ["scan failed"] for p in blobs}


def working_tree_secrets(repo: str, paths: Sequence[str]) -> Dict[str, List[str]]:
    """The same check on the files as they are on disk, for the warning shown before a commit.

    It must agree with ``introduced_secrets``: a file refused at commit time without having been
    listed in the warning leaves the user no way to approve it.
    """
    found: Dict[str, Set[Tuple[str, str]]] = {}
    for path in paths:
        full = os.path.join(repo, *path.split("/"))
        try:
            if os.path.isfile(full):
                with open(full, "rb") as handle:
                    hits = _secrets_in(handle.read(SCAN_BYTES))
                if hits:
                    found[path] = hits
        except OSError:
            continue                                     # unreadable: staging reports it by name
    if not found:
        return {}
    return _minus_committed(repo, found, _safety().local_sha(repo, "HEAD"), None, None)


# ── helpers ───────────────────────────────────────────────────────────────────

def _nul(items: Sequence[str]) -> bytes:
    return "".join(f"{item}\0" for item in items).encode("utf-8")


def _quote(path: str) -> str:
    if not path.startswith('"') and "\n" not in path:
        return path
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _is_lfs_hook(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = [ln.strip() for ln in handle.read(4096).splitlines()]
    except OSError:
        return False
    body = [ln for ln in lines if ln and not ln.startswith("#") and "command -v git-lfs" not in ln]
    return bool(body) and all(ln.startswith("git lfs post-commit") for ln in body)
