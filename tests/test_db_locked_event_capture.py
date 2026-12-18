"""Capture-only telemetry for sqlite "database is locked" failures.

Production workers share one local SQLite WAL file across independent
connections. The rare locked failure is suspected to come from the
6-hourly online backup or the WAL checkpoint guard stalling, but the
Discloud logs API retains only ~2 minutes of stdout, so every
occurrence's traceback vanished before it could be read. ``Database``
now wraps the local connection so a locked error appends a durable
JSONL record beside the database file; these tests pin that the record
lands for locked errors, does not land for other errors, and that the
original error still propagates untouched.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from sniperplug.storage.db import Database, _LockedEventConnection
from sniperplug.storage.local_sqlite import LOCKED_EVENTS_FILENAME


def _clear_turso_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "TURSO_DATABASE_URL",
        "TURSO_AUTH_TOKEN",
        "LIBSQL_URL",
        "LIBSQL_AUTH_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)


def _read_records(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@pytest.mark.asyncio
async def test_locked_error_through_database_connection_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_turso_env(monkeypatch)
    database_path = tmp_path / "data" / "sniperplug.sqlite3"
    db = Database(str(database_path))
    await db.connect()
    try:
        conn = db.require_conn()
        await conn.execute(
            "CREATE TABLE sample (id INTEGER PRIMARY KEY, label TEXT NOT NULL)"
        )
        await conn.commit()
        # Fail fast instead of waiting out the busy timeout.
        await conn.execute("PRAGMA busy_timeout=0")

        # A second, independent connection holds the write lock, exactly
        # like another worker (or a stalled backup/checkpoint) would.
        holder = sqlite3.connect(database_path)
        try:
            holder.execute("BEGIN IMMEDIATE")
            holder.execute("INSERT INTO sample (label) VALUES ('holder')")
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                await conn.execute("INSERT INTO sample (label) VALUES ('blocked')")
        finally:
            holder.rollback()
            holder.close()
    finally:
        await db.close()

    record_path = tmp_path / "data" / LOCKED_EVENTS_FILENAME
    records = _read_records(record_path)
    assert len(records) == 1
    record = records[0]
    assert record["operation"] == "execute"
    assert "INSERT INTO sample" in record["sql"]
    assert "database is locked" in record["error"]
    assert "database is locked" in record["traceback"]
    assert "OperationalError" in record["traceback"]
    assert record["ts"]
    assert record["pid"]


@pytest.mark.asyncio
async def test_non_locked_error_through_database_connection_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_turso_env(monkeypatch)
    database_path = tmp_path / "data" / "sniperplug.sqlite3"
    db = Database(str(database_path))
    await db.connect()
    try:
        conn = db.require_conn()
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            await conn.execute("INSERT INTO missing_table VALUES (1)")
    finally:
        await db.close()

    assert not (tmp_path / "data" / LOCKED_EVENTS_FILENAME).exists()


class _StubConnection:
    """Minimal stand-in whose operations raise a fixed error."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def execute(self, sql, params=None):  # noqa: ANN001, ANN202
        raise self._exc

    async def commit(self):  # noqa: ANN202
        raise self._exc


@pytest.mark.asyncio
async def test_locked_commit_is_recorded_and_reraised(tmp_path: Path) -> None:
    record_path = tmp_path / LOCKED_EVENTS_FILENAME
    conn = _LockedEventConnection(
        _StubConnection(sqlite3.OperationalError("database is locked")),
        record_path,
    )

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await conn.commit()

    records = _read_records(record_path)
    assert len(records) == 1
    assert records[0]["operation"] == "commit"
    assert records[0]["sql"] is None
    assert "database is locked" in records[0]["traceback"]


@pytest.mark.asyncio
async def test_capture_failure_never_masks_the_original_error(
    tmp_path: Path,
) -> None:
    # Point the record path inside a file (not a directory) so the append
    # itself fails; the locked error must still reach the caller.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    conn = _LockedEventConnection(
        _StubConnection(sqlite3.OperationalError("database is locked")),
        blocker / LOCKED_EVENTS_FILENAME,
    )

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        await conn.execute("INSERT INTO sample VALUES (1)")
