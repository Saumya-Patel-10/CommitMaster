"""Rules shared by the desktop client and the server for cross-device sync.

Pure Python, no third-party imports: the server image copies this file.

A synced change is ``{"kind", "record_id", "updated_at", "deleted", "payload"}``.

* ``preference`` records hold one preference each (``record_id`` = its name), so
  last-writer-wins per record is last-writer-wins per field.
* ``commit``, ``finding`` and ``memory`` records are append-only or owned by one
  record id, so two devices never fight over the same row.
* Secrets never travel: payload keys that look like credentials are refused,
  and API keys are not syncable preferences.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Tuple

PROTOCOL_VERSION = 1
MAX_BATCH = 200
MAX_PAGE = 500
MAX_PAYLOAD_BYTES = 16 * 1024

KINDS = frozenset({"preference", "commit", "finding", "memory"})
APPEND_ONLY = frozenset({"commit"})

# Preferences that may leave the device. API keys and local paths stay local.
SYNCABLE_PREFERENCES = frozenset({
    "watched_apps", "auto_commit", "skip_sensitive", "session_end_grace", "ai_model", "theme",
    "notifications", "accent_color", "font_family", "font_scale", "ui_density", "auto_push",
    "ask_before_push", "ai_provider", "openai_model", "claude_model", "gemini_model",
    "reminder_interval_enabled", "reminder_interval_hours", "reminder_interval_minutes",
    "reminder_app_monitor_enabled", "reminder_only_if_dirty", "bg_pattern", "track_log_files",
})

_SECRET_KEY = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|credential|private[_-]?key|diff|source)")
_RECORD_ID = re.compile(r"^[A-Za-z0-9_.:\-]{1,128}$")
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")


class SyncError(ValueError):
    """A change that must not be stored or sent. The message is safe to show."""


def validate_change(change: Dict[str, Any]) -> Dict[str, Any]:
    """Return a normalised copy of ``change`` or raise ``SyncError``."""
    if not isinstance(change, dict):
        raise SyncError("change must be an object")
    kind = change.get("kind")
    record_id = str(change.get("record_id") or "")
    updated_at = str(change.get("updated_at") or "")
    if kind not in KINDS:
        raise SyncError(f"unknown kind: {kind!r}")
    if not _RECORD_ID.match(record_id):
        raise SyncError("invalid record_id")
    if not _TIMESTAMP.match(updated_at):
        raise SyncError("updated_at must be UTC ISO-8601 ending in Z")
    deleted = bool(change.get("deleted"))
    payload = change.get("payload") or {}
    if not isinstance(payload, dict):
        raise SyncError("payload must be an object")
    if kind == "preference":
        if record_id not in SYNCABLE_PREFERENCES:
            raise SyncError(f"preference {record_id!r} is not synced")
        if set(payload) - {"value"}:
            raise SyncError("a preference payload holds only 'value'")
    bad = [k for k in _walk_keys(payload) if _SECRET_KEY.search(k)]
    if bad:
        raise SyncError(f"payload field not allowed: {bad[0]}")
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if len(blob.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise SyncError("payload too large")
    return {"kind": kind, "record_id": record_id, "updated_at": updated_at,
            "deleted": deleted, "payload": payload}


def _walk_keys(value: Any) -> List[str]:
    keys: List[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            keys.append(str(k))
            keys.extend(_walk_keys(v))
    elif isinstance(value, list):
        for v in value:
            keys.extend(_walk_keys(v))
    return keys


def wins(incoming: Tuple[str, str], current: Tuple[str, str]) -> bool:
    """Last-writer-wins on (updated_at, device_id); the device id breaks exact ties."""
    return tuple(incoming) > tuple(current)
