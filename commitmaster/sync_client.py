"""Offline-first sync of preferences and commit history across devices.

Local writes go to SQLite first, then into ``sync_outbox``. ``sync_now`` pushes
the outbox in batches (each with an idempotency key, so a retried batch is
applied once), then pulls newer changes page by page from the last revision it
saw. Nothing is lost while offline: the outbox waits for the next sync.

Only what ``sync_protocol`` allows leaves the device: no API keys, tokens,
passwords, diffs, source code or local repository paths.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

import requests

from commitmaster import sync_protocol
from commitmaster.logger import get
from commitmaster.migrations import Migration

log = get("sync_client")

_RETRIES = 3
_TIMEOUT = 10
_sync_lock = threading.Lock()


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ── local schema ─────────────────────────────────────────────────────────────

def _m2_sync_tables(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_outbox (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            kind       TEXT    NOT NULL,
            record_id  TEXT    NOT NULL,
            updated_at TEXT    NOT NULL,
            deleted    INTEGER NOT NULL DEFAULT 0,
            payload    TEXT    NOT NULL,
            UNIQUE (user_id, kind, record_id)
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_state (
            user_id INTEGER NOT NULL,
            key     TEXT    NOT NULL,
            value   TEXT    NOT NULL,
            PRIMARY KEY (user_id, key)
        )""")
    cur.execute("PRAGMA table_info(commit_activity)")
    if "sync_id" not in {row[1] for row in cur.fetchall()}:
        cur.execute("ALTER TABLE commit_activity ADD COLUMN sync_id TEXT")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_commit_activity_sync_id ON commit_activity (sync_id) "
                "WHERE sync_id IS NOT NULL")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_commit_activity_user_time ON commit_activity (user_id, committed_at)")


DESKTOP_MIGRATIONS = [Migration(2, "sync outbox and state", _m2_sync_tables)]


# ── state helpers ────────────────────────────────────────────────────────────

def _state(conn, user_id: int, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM sync_state WHERE user_id = ? AND key = ?", (user_id, key)).fetchone()
    return row[0] if row else default


def _set_state(conn, user_id: int, key: str, value: str) -> None:
    conn.execute("INSERT INTO sync_state (user_id, key, value) VALUES (?, ?, ?) "
                 "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value", (user_id, key, value))


def device_id(conn) -> str:
    value = _state(conn, 0, "device_id")
    if not value:
        value = uuid.uuid4().hex
        _set_state(conn, 0, "device_id", value)
        conn.commit()
    return value


# ── recording local changes ──────────────────────────────────────────────────

def enqueue(conn, user_id: int, kind: str, record_id: str, payload: Dict[str, Any], *,
            deleted: bool = False, updated_at: Optional[str] = None, commit: bool = True) -> bool:
    """Queue one change for upload. Returns False (and queues nothing) if it may not sync."""
    try:
        change = sync_protocol.validate_change({"kind": kind, "record_id": record_id, "deleted": deleted,
                                                "updated_at": updated_at or now_iso(), "payload": payload})
    except sync_protocol.SyncError as exc:
        log.debug("Not synced (%s): %s/%s", exc, kind, record_id)
        return False
    conn.execute("""
        INSERT INTO sync_outbox (user_id, kind, record_id, updated_at, deleted, payload)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, kind, record_id) DO UPDATE SET updated_at = excluded.updated_at,
            deleted = excluded.deleted, payload = excluded.payload
    """, (user_id, change["kind"], change["record_id"], change["updated_at"], 1 if deleted else 0,
          json.dumps(change["payload"], separators=(",", ":"))))
    if commit:
        conn.commit()
    return True


def pending_count(conn, user_id: int) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM sync_outbox WHERE user_id = ?", (user_id,)).fetchone()[0])


# ── applying remote changes ──────────────────────────────────────────────────

def _apply_remote(conn, user_id: int, change: Dict[str, Any]) -> None:
    kind, record_id, payload = change["kind"], change["record_id"], change.get("payload") or {}
    pending = conn.execute("SELECT updated_at FROM sync_outbox WHERE user_id = ? AND kind = ? AND record_id = ?",
                           (user_id, kind, record_id)).fetchone()
    if pending and pending[0] > change.get("updated_at", ""):
        return                                   # a newer local edit is waiting to upload
    if kind == "preference" and not change.get("deleted"):
        if record_id not in sync_protocol.SYNCABLE_PREFERENCES:
            return
        cols = {row[1] for row in conn.execute("PRAGMA table_info(user_preferences)")}
        if record_id in cols:
            conn.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (user_id,))
            conn.execute(f"UPDATE user_preferences SET {record_id} = ? WHERE user_id = ?",
                         (payload.get("value"), user_id))
    elif kind == "commit":
        conn.execute("""
            INSERT OR IGNORE INTO commit_activity
                (user_id, repo_path, repo_name, commit_hash, commit_msg, files_count, status, sync_id)
            VALUES (?, '', ?, ?, ?, ?, ?, ?)
        """, (user_id, str(payload.get("repo_name") or ""), str(payload.get("commit_hash") or ""),
              str(payload.get("message") or ""), int(payload.get("files_count") or 0),
              str(payload.get("status") or "committed"), record_id))
    else:
        # finding / memory records are stored as-is for the features that read them.
        _set_state(conn, user_id, f"record:{kind}:{record_id}",
                   json.dumps({"deleted": bool(change.get("deleted")), "payload": payload}))


# ── network ──────────────────────────────────────────────────────────────────

def _request(method: str, url: str, headers: Dict[str, str], **kw) -> requests.Response:
    delay = 0.5
    for attempt in range(1, _RETRIES + 1):
        try:
            resp = requests.request(method, url, headers=headers, timeout=_TIMEOUT, **kw)
            if resp.status_code < 500:
                return resp
        except requests.RequestException:
            if attempt == _RETRIES:
                raise
        if attempt < _RETRIES:
            time.sleep(delay)
            delay *= 2
    return resp


def sync_now(conn, user_id: int, server_url: str, token: str) -> Dict[str, Any]:
    """Push the outbox, then pull newer changes. Safe to call repeatedly."""
    summary = {"pushed": 0, "pulled": 0, "rejected": 0, "error": ""}
    if not server_url or not token:
        summary["error"] = "not signed in to a sync server"
        return summary
    base = server_url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    with _sync_lock:
        dev = device_id(conn)
        try:
            # push
            while True:
                rows = conn.execute("SELECT id, kind, record_id, updated_at, deleted, payload FROM sync_outbox "
                                    "WHERE user_id = ? ORDER BY id LIMIT ?",
                                    (user_id, sync_protocol.MAX_BATCH)).fetchall()
                if not rows:
                    break
                changes = [{"kind": r[1], "record_id": r[2], "updated_at": r[3], "deleted": bool(r[4]),
                            "payload": json.loads(r[5])} for r in rows]
                key = hashlib.sha256(json.dumps([dev, [(r[0], r[3]) for r in rows]]).encode()).hexdigest()
                resp = _request("POST", f"{base}/api/sync/push", headers,
                                json={"idempotency_key": key, "device_id": dev, "changes": changes})
                if resp.status_code == 400:
                    # The server's rules refused this batch; keeping it would block every later sync.
                    log.warning("Sync server refused a batch: %s", resp.text[:200])
                    summary["rejected"] += len(rows)
                elif resp.status_code != 200:
                    summary["error"] = f"push failed (HTTP {resp.status_code})"
                    return summary
                else:
                    summary["pushed"] += len(rows)
                for r in rows:   # drop only what was sent; a newer edit made meanwhile stays queued
                    conn.execute("DELETE FROM sync_outbox WHERE id = ? AND updated_at = ?", (r[0], r[3]))
                conn.commit()
            # pull
            since = int(_state(conn, user_id, "pull_rev", "0") or 0)
            while True:
                resp = _request("GET", f"{base}/api/sync/pull", headers,
                                params={"since": since, "limit": sync_protocol.MAX_PAGE})
                if resp.status_code != 200:
                    summary["error"] = f"pull failed (HTTP {resp.status_code})"
                    return summary
                page = resp.json()
                for change in page.get("changes", []):
                    _apply_remote(conn, user_id, change)
                    summary["pulled"] += 1
                since = int(page.get("next", since))
                _set_state(conn, user_id, "pull_rev", str(since))
                conn.commit()
                if not page.get("has_more"):
                    break
        except requests.RequestException as exc:
            summary["error"] = f"offline ({type(exc).__name__}); changes stay queued"
        return summary


def sync_in_background(user_id: int) -> None:
    """Fire-and-forget sync on its own thread and its own database connection."""
    def worker():
        from commitmaster import database as db
        try:
            url = db.get_server_url()
            token = db.get_active_session_token()
            if url and token:
                result = sync_now(db.get_conn(), user_id, url, token)
                if result["error"]:
                    log.info("Sync incomplete: %s", result["error"])
        except Exception as exc:                       # noqa: BLE001
            log.warning("Background sync failed: %s", type(exc).__name__)
        finally:
            db.close_conn()
    threading.Thread(target=worker, name="cm-sync", daemon=True).start()
