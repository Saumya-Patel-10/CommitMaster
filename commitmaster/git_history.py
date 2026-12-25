"""Git history for very large repositories, without blocking the UI.

* ``iter_commits`` streams ``git log`` and stops the process as soon as it has
  the page it needs, so the first page of a million-commit repository costs
  about the same as the first page of a small one.
* ``HistoryIndex`` keeps a per-repository SQLite index (hash, parents, author,
  time, subject) and updates it incrementally from the last indexed HEAD; a
  rewritten history is detected and rebuilt. Rows are written in batches while
  git streams, so memory stays flat.
* ``commit_count`` is cached by HEAD, so the dashboards never re-count a large
  repository on the UI thread.
* ``submit`` runs work on a small shared pool (bounded concurrency).
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import os
import sqlite3
import subprocess
import threading
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from commitmaster.git_runner import hardened_env
from commitmaster.logger import get

log = get("git_history")

_FIELD, _RECORD = "\x1f", "\x1e"
_FORMAT = "%H%x1f%P%x1f%an%x1f%ae%x1f%at%x1f%s%x1e"
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_CHUNK = 1 << 16
_INSERT_BATCH = 5000

_pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(2, min(4, (os.cpu_count() or 2) // 2)),
                                              thread_name_prefix="cm-history")


class Cancelled(Exception):
    pass


def submit(fn: Callable, *args, **kwargs) -> concurrent.futures.Future:
    """Run ``fn`` on the shared history pool (at most a few git processes at once)."""
    return _pool.submit(fn, *args, **kwargs)


def _git(repo: str, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, env=hardened_env(), creationflags=_NOWIN)


def head_sha(repo: str) -> Optional[str]:
    r = _git(repo, "rev-parse", "--verify", "--quiet", "HEAD", timeout=20)
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def _parse(record: str) -> Optional[Dict[str, object]]:
    parts = record.lstrip("\r\n").split(_FIELD)
    if len(parts) < 6 or len(parts[0]) < 7:
        return None
    return {"hash": parts[0], "parents": parts[1].split(), "author": parts[2], "email": parts[3],
            "time": int(parts[4] or 0), "subject": parts[5]}


def iter_commits(repo: str, rev_range: str = "HEAD", *, skip: int = 0, limit: Optional[int] = None,
                 cancel: Optional[threading.Event] = None) -> Iterator[Dict[str, object]]:
    """Yield commits newest first, streaming. Stops git early when ``limit`` is reached."""
    args = ["git", "-C", repo, "log", f"--format={_FORMAT}", "--no-color"]
    if skip:
        args.append(f"--skip={int(skip)}")
    if limit is not None:
        args.append(f"--max-count={int(limit)}")
    args += [rev_range, "--"]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=hardened_env(),
                            creationflags=_NOWIN)
    buf = ""
    count = 0
    try:
        assert proc.stdout is not None
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            chunk = proc.stdout.read1(_CHUNK)
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="replace")
            *records, buf = buf.split(_RECORD)
            for rec in records:
                commit = _parse(rec)
                if commit:
                    yield commit
                    count += 1
                    if limit is not None and count >= limit:
                        return
        commit = _parse(buf)
        if commit and (limit is None or count < limit):
            yield commit
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def page(repo: str, offset: int = 0, limit: int = 200) -> List[Dict[str, object]]:
    """One page of history straight from git (no index needed)."""
    return list(iter_commits(repo, skip=offset, limit=limit))


# ── commit count cache ───────────────────────────────────────────────────────

_counts: Dict[str, Tuple[str, int]] = {}
_count_lock = threading.Lock()


def cached_count(repo: str) -> Optional[int]:
    """The cached count if HEAD has not moved, else None. Costs one rev-parse."""
    head = head_sha(repo)
    if head is None:
        return 0
    with _count_lock:
        hit = _counts.get(os.path.realpath(repo))
    return hit[1] if hit and hit[0] == head else None


def commit_count(repo: str, *, wait: bool = True, on_ready: Optional[Callable[[int], None]] = None) -> Optional[int]:
    """Commits reachable from HEAD, cached by HEAD. With ``wait=False`` an uncached
    count is computed on the pool and ``None`` is returned (``on_ready`` gets it later)."""
    key = os.path.realpath(repo)
    head = head_sha(repo)
    if head is None:
        return 0
    with _count_lock:
        hit = _counts.get(key)
    if hit and hit[0] == head:
        return hit[1]

    def compute() -> int:
        r = _git(repo, "rev-list", "--count", head, timeout=600)
        n = int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else 0
        with _count_lock:
            _counts[key] = (head, n)
        if on_ready:
            on_ready(n)
        return n

    if wait:
        return compute()
    submit(compute)
    return None


# ── incremental index ────────────────────────────────────────────────────────

def _index_path(repo: str, base_dir: Optional[str] = None) -> str:
    if base_dir is None:
        from commitmaster import paths
        base_dir = os.path.join(paths.get_data_dir(), "history")
    os.makedirs(base_dir, exist_ok=True)
    key = hashlib.sha1(os.path.normcase(os.path.realpath(repo)).encode("utf-8")).hexdigest()[:20]
    return os.path.join(base_dir, f"{key}.db")


def _row(c: Dict[str, object]) -> Tuple:
    return (c["hash"], " ".join(c["parents"]), c["author"], c["email"], c["time"], c["subject"])


_INSERT = "INSERT OR IGNORE INTO commits (seq, sha, parents, author, email, at, subject) VALUES (?, ?, ?, ?, ?, ?, ?)"


class HistoryIndex:
    """A per-repository commit index that is updated, not rebuilt, as HEAD moves.

    ``seq`` orders rows newest-first when sorted descending: a full build gives
    the newest commit 0 and older ones -1, -2, ...; commits added later get
    numbers above the current maximum.
    """

    def __init__(self, repo: str, base_dir: Optional[str] = None):
        self.repo = repo
        self.path = _index_path(repo, base_dir)
        self._lock = threading.Lock()
        conn = self._conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS commits (
                seq INTEGER PRIMARY KEY, sha TEXT NOT NULL UNIQUE, parents TEXT NOT NULL,
                author TEXT NOT NULL, email TEXT NOT NULL, at INTEGER NOT NULL, subject TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        conn.close()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def update(self, cancel: Optional[threading.Event] = None) -> Dict[str, object]:
        """Bring the index up to HEAD. Returns {"added", "rebuilt", "head"}."""
        with self._lock:
            head = head_sha(self.repo)
            conn = self._conn()
            try:
                row = conn.execute("SELECT value FROM meta WHERE key = 'head'").fetchone()
                indexed = row[0] if row else None
                if head is None or indexed == head:
                    return {"added": 0, "rebuilt": False, "head": head}
                rebuilt = indexed is None or _git(self.repo, "merge-base", "--is-ancestor",
                                                  indexed, head).returncode != 0
                added = 0
                if rebuilt:
                    conn.execute("DELETE FROM commits")
                    batch: List[Tuple] = []
                    for c in iter_commits(self.repo, head, cancel=cancel):
                        batch.append((-added,) + _row(c))
                        added += 1
                        if len(batch) >= _INSERT_BATCH:
                            conn.executemany(_INSERT, batch)
                            batch.clear()
                    conn.executemany(_INSERT, batch)
                else:
                    new = [_row(c) for c in iter_commits(self.repo, f"{indexed}..{head}", cancel=cancel)]
                    top = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM commits").fetchone()[0]
                    added = len(new)
                    conn.executemany(_INSERT, [(top + added - i,) + r for i, r in enumerate(new)])
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('head', ?)", (head,))
                conn.commit()
                return {"added": added, "rebuilt": rebuilt, "head": head}
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def count(self) -> int:
        conn = self._conn()
        try:
            return conn.execute("SELECT COUNT(*) FROM commits").fetchone()[0]
        finally:
            conn.close()

    def page(self, offset: int = 0, limit: int = 200) -> List[Dict[str, object]]:
        return self._select("ORDER BY seq DESC LIMIT ? OFFSET ?", (int(limit), int(offset)))

    def search(self, text: str, limit: int = 200) -> List[Dict[str, object]]:
        like = f"%{text}%"
        return self._select("WHERE subject LIKE ? OR author LIKE ? OR sha LIKE ? ORDER BY seq DESC LIMIT ?",
                            (like, like, f"{text}%", int(limit)))

    def _select(self, tail: str, params: Tuple) -> List[Dict[str, object]]:
        conn = self._conn()
        try:
            rows = conn.execute("SELECT sha, parents, author, email, at, subject FROM commits " + tail,
                                params).fetchall()
        finally:
            conn.close()
        return [{"hash": r[0], "parents": r[1].split(), "author": r[2], "email": r[3], "time": r[4],
                 "subject": r[5]} for r in rows]
