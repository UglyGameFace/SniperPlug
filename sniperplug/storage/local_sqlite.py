from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import traceback
from typing import Any


LOCAL_SQLITE_BUSY_TIMEOUT_MS = 15_000

# Durable capture for "database is locked" failures. The Discloud logs API
# only retains a couple of minutes of stdout, so every locked-error
# traceback vanished before it could be read. Records land in a JSONL file
# beside the database file (the same durable directory that already holds
# the WAL file and the backups/ folder) so the next occurrence names the
# operation that was blocked, with its full traceback, long after the
# stdout window has rotated away.
LOCKED_EVENTS_FILENAME = "db_locked_events.jsonl"
_LOCKED_SQL_SNIPPET_CHARS = 500


def locked_events_path_for(database_path: str | Path) -> Path:
    """Where locked-error records for ``database_path`` are appended."""

    return Path(database_path).parent / LOCKED_EVENTS_FILENAME


def is_database_locked_error(exc: BaseException) -> bool:
    return "database is locked" in str(exc or "").lower()


def record_database_locked_event(
    record_path: str | Path,
    *,
    operation: str,
    sql: str | None,
    exc: BaseException,
) -> bool:
    """Append one locked-error record; best-effort and never raises.

    Capture only: the caller re-raises the original error untouched, so no
    retry, abort, or cursor behavior changes. The append is a plain file
    write (never a database write) wrapped so a telemetry failure can
    never block or break the operation that hit the lock.
    """

    try:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(),
            "operation": str(operation),
            "sql": (str(sql)[:_LOCKED_SQL_SNIPPET_CHARS] if sql else None),
            "error": str(exc),
            "traceback": "".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            ),
        }
        path = Path(record_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


async def configure_local_sqlite_connection(db: Any) -> bool:
    """Give independent local worker connections time to serialize writes.

    The canonical bot, HP watcher and Target watcher deliberately use separate
    SQLite connections to the same WAL file. SQLite still allows only one writer
    at a time, so a bounded busy timeout prevents ordinary short write overlap
    from surfacing as an immediate ``database is locked`` failure.
    """

    if str(getattr(db, "backend", "")).strip().lower() != "sqlite":
        return False
    conn = db.require_conn()
    await conn.execute(f"PRAGMA busy_timeout={LOCAL_SQLITE_BUSY_TIMEOUT_MS};")
    await conn.commit()
    return True
