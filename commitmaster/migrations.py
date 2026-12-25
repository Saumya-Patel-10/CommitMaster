"""Numbered, run-once schema migrations for the desktop and server databases.

The original ``init_db`` code stays the baseline (it is idempotent and runs on
every start). Every schema change after it is a ``Migration`` with the next
version number; each one runs once, inside a transaction, and is recorded in
``schema_migrations``. Never edit or renumber a migration that has shipped.
"""
from __future__ import annotations

import datetime as _dt
from typing import Callable, List, NamedTuple


class Migration(NamedTuple):
    version: int
    name: str
    apply: Callable  # apply(cursor) -> None


def current_version(conn) -> int:
    cur = conn.cursor()
    cur.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
    cur.execute("SELECT MAX(version) FROM schema_migrations")
    row = cur.fetchone()
    return int(row[0] or 0)


def migrate(conn, migrations: List[Migration]) -> List[int]:
    """Apply every migration newer than the database's version, in order."""
    versions = [m.version for m in migrations]
    if versions != sorted(set(versions)):
        raise ValueError("migration versions must be unique and ascending")
    done = current_version(conn)
    conn.commit()
    applied: List[int] = []
    for m in migrations:
        if m.version <= done:
            continue
        cur = conn.cursor()
        try:
            m.apply(cur)
            cur.execute("INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                        (m.version, m.name, _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        applied.append(m.version)
    return applied
