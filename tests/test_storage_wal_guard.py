from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os

import aiosqlite

from sniperplug.services.storage_wal_guard import (
    STATE_TABLE,
    attempt_truncate_checkpoint,
    evaluate_wal_alarm_snapshot,
    maybe_maintain_wal,
    measure_sqlite_file_sizes,
)


NOW = datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)
GIB = 1024 * 1024 * 1024


class FakeUser:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, text):
        self.sent.append(text)


class FakeBot:
    def __init__(self, user):
        self._user = user

    def get_user(self, owner_id):
        return self._user


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


def test_evaluation_fires_once_then_waits_for_remind_interval() -> None:
    base = dict(wal_bytes=3 * GIB, db_bytes=200 * 1024 * 1024, now=NOW)
    first = evaluate_wal_alarm_snapshot(alarm_fired=False, **base)
    assert first.active and first.should_fire

    fired = evaluate_wal_alarm_snapshot(
        alarm_fired=True,
        alarm_fired_at=NOW.isoformat(),
        **base,
    )
    assert fired.active and not fired.should_fire and not fired.should_remind

    later = evaluate_wal_alarm_snapshot(
        alarm_fired=True,
        alarm_fired_at=NOW.isoformat(),
        **{**base, "now": NOW + timedelta(hours=6, minutes=1)},
    )
    assert later.should_remind


def test_evaluation_recovers_only_after_firing() -> None:
    small = dict(wal_bytes=1024, db_bytes=1024, now=NOW)
    quiet = evaluate_wal_alarm_snapshot(alarm_fired=False, **small)
    assert not quiet.active and not quiet.should_recover

    recovered = evaluate_wal_alarm_snapshot(alarm_fired=True, **small)
    assert recovered.should_recover


def test_evaluation_db_file_alone_can_trigger() -> None:
    evaluation = evaluate_wal_alarm_snapshot(
        wal_bytes=1024,
        db_bytes=3 * GIB,
        alarm_fired=False,
        now=NOW,
    )
    assert evaluation.active and evaluation.should_fire
    assert any("Database file" in c for c in evaluation.conditions)


def test_evaluation_unknown_sizes_never_active() -> None:
    evaluation = evaluate_wal_alarm_snapshot(
        wal_bytes=None,
        db_bytes=None,
        alarm_fired=False,
        now=NOW,
    )
    assert not evaluation.active and not evaluation.should_fire


def test_checkpoint_truncates_a_real_wal_file(tmp_path) -> None:
    async def run() -> None:
        path = tmp_path / "guard.sqlite3"
        conn = await aiosqlite.connect(str(path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("CREATE TABLE t (value TEXT)")
        await conn.commit()
        # Write enough to grow the WAL well past one 4MB autocheckpoint
        # unit without committing the final transaction's checkpoint away.
        payload = "x" * 4096
        for index in range(300):
            await conn.execute("INSERT INTO t VALUES (?)", (f"{index}-{payload}",))
        await conn.commit()
        db_bytes, wal_bytes = await measure_sqlite_file_sizes(conn)
        assert db_bytes is not None and db_bytes > 0
        assert wal_bytes is not None and wal_bytes >= 0

        result = await attempt_truncate_checkpoint(conn)
        assert result.attempted is True
        assert result.busy == 0
        _, wal_after = await measure_sqlite_file_sizes(conn)
        assert wal_after == 0
        await conn.close()

    asyncio.run(run())


def test_maybe_maintain_wal_end_to_end_fire_and_recovery(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        path = tmp_path / "guard.sqlite3"
        conn = await aiosqlite.connect(str(path))
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("CREATE TABLE t (value TEXT)")
        await conn.commit()
        db = FakeDatabase(conn)
        user = FakeUser()
        bot = FakeBot(user)

        # Threshold of 1 byte: the live WAL/DB pair is past the line even
        # after the (successful) truncate checkpoint shrinks the WAL,
        # because the database file itself counts.
        sent = await maybe_maintain_wal(
            bot, db, now=NOW, wal_alert_bytes=1, db_alert_bytes=1
        )
        assert sent is True
        assert len(user.sent) == 1
        assert "crossed the size line" in user.sent[0]

        cursor = await conn.execute(
            f"SELECT alarm_fired, last_checkpoint_attempt_at, last_wal_bytes "
            f"FROM {STATE_TABLE} WHERE scope = 'global'"
        )
        row = await cursor.fetchone()
        assert int(row[0]) == 1
        assert row[1] == NOW.isoformat()
        assert row[2] is not None

        # No repeat while the episode is fresh.
        sent = await maybe_maintain_wal(
            bot, db, now=NOW + timedelta(minutes=20),
            wal_alert_bytes=1, db_alert_bytes=1,
        )
        assert sent is False
        assert len(user.sent) == 1

        # Thresholds back to sane values: the episode clears and the
        # owner gets exactly one recovery note.
        sent = await maybe_maintain_wal(
            bot, db, now=NOW + timedelta(minutes=40),
            wal_alert_bytes=10 * GIB, db_alert_bytes=10 * GIB,
        )
        assert sent is True
        assert len(user.sent) == 2
        assert "back under the size line" in user.sent[1]
        await conn.close()

    asyncio.run(run())


def test_maybe_maintain_wal_silent_for_memory_database(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        user = FakeUser()
        sent = await maybe_maintain_wal(FakeBot(user), db, now=NOW)
        assert sent is False
        assert user.sent == []
        await conn.close()

    asyncio.run(run())
