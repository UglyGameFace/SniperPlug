"""WAL size guard for the local SQLite database.

Measured live 2026-12-11: the production database file is 214M and
healthy (freelist 1 page, current WAL generation ~3.5MB, passive
checkpoints answering instantly), but the WAL *file* is 25.8G — fossil
size from a past growth episode. SQLite never returns WAL space on its
own: the file only shrinks on ``wal_checkpoint(TRUNCATE)`` or a clean
close of the last connection, and the bot runs 24/7 without closing, so
nothing self-heals. Left alone, the fossil file wastes disk and any
future WAL growth episode stacks on top of it.

This module rides the bot's existing fanout cadence (the same call site
as the HP watcher alarm) and:

* attempts a bounded ``wal_checkpoint(TRUNCATE)`` at most once per
  ``CHECKPOINT_INTERVAL_MINUTES`` — it no-ops with busy=1 whenever a
  reader is active, so attempting it is always safe, and the first
  successful attempt reclaims the fossil space;
* DMs the owner when the WAL or database file stays past a stated
  threshold *after* the checkpoint attempt — once per episode, at most
  every ``REMIND_HOURS`` while it persists, with one recovery note when
  it clears. Same delivery pattern and state discipline as
  ``hp_watcher_alarm``.

Everything is best-effort: a broken guard must never break the fanout
cycle that hosts it. Non-file databases (in-memory, remote backends)
measure as "no file" and stay silent.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sniperplug.services.hp_watcher_alarm import _send_owner_dm


log = logging.getLogger("sniperplug.storage.wal_guard")

STATE_TABLE = "storage_wal_guard_state"
_STATE_SCOPE = "global"
_STATE_ATTR = "_sniperplug_storage_wal_guard_ready"

WAL_ALERT_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB
DB_ALERT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
CHECKPOINT_INTERVAL_MINUTES = 30
REMIND_HOURS = 6
ALARM_RETRY_MINUTES = 30


@dataclass(frozen=True)
class WalAlarmEvaluation:
    should_fire: bool = False
    should_remind: bool = False
    should_recover: bool = False
    active: bool = False
    conditions: tuple[str, ...] = ()
    wal_bytes: int | None = None
    db_bytes: int | None = None


@dataclass(frozen=True)
class WalCheckpointResult:
    attempted: bool = False
    busy: int | None = None
    log_frames: int | None = None
    checkpointed_frames: int | None = None
    duration_seconds: float = 0.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _row_get(row: Any, key: str, index: int) -> Any:
    if row is None:
        return None
    try:
        return row[key]
    except Exception:
        pass
    try:
        return row[index]
    except Exception:
        pass
    if isinstance(row, dict):
        return row.get(key)
    return getattr(row, key, None)


def _gib(size: int | None) -> str:
    if size is None:
        return "unknown"
    return f"{size / (1024 ** 3):.2f} GiB"


def evaluate_wal_alarm_snapshot(
    *,
    wal_bytes: int | None,
    db_bytes: int | None,
    wal_alert_bytes: int = WAL_ALERT_BYTES,
    db_alert_bytes: int = DB_ALERT_BYTES,
    alarm_fired: bool,
    alarm_fired_at: str = "",
    alarm_attempt_at: str = "",
    now: datetime,
) -> WalAlarmEvaluation:
    """Pure alarm decision over one measured snapshot.

    Active when either file is past its threshold. Fires once per
    episode, reminds at most every ``REMIND_HOURS`` while it persists,
    and reports recovery when it clears after having fired. A failed DM
    attempt is retried no sooner than ``ALARM_RETRY_MINUTES`` later.
    Unknown sizes (non-file database) are never active.
    """

    conditions: list[str] = []
    if wal_bytes is not None and wal_bytes > int(wal_alert_bytes):
        conditions.append(
            f"WAL file is {_gib(wal_bytes)} (alert line {_gib(int(wal_alert_bytes))})"
        )
    if db_bytes is not None and db_bytes > int(db_alert_bytes):
        conditions.append(
            f"Database file is {_gib(db_bytes)} (alert line {_gib(int(db_alert_bytes))})"
        )
    active = bool(conditions)
    base = dict(active=active, conditions=tuple(conditions), wal_bytes=wal_bytes, db_bytes=db_bytes)
    if not active:
        if alarm_fired:
            return WalAlarmEvaluation(should_recover=True, **base)
        return WalAlarmEvaluation(**base)

    attempt = _parse_datetime(alarm_attempt_at)
    attempt_recent = (
        attempt is not None and now - attempt < timedelta(minutes=ALARM_RETRY_MINUTES)
    )
    if not alarm_fired:
        if attempt_recent:
            return WalAlarmEvaluation(**base)
        return WalAlarmEvaluation(should_fire=True, **base)
    fired_at = _parse_datetime(alarm_fired_at)
    if fired_at is not None and now - fired_at >= timedelta(hours=REMIND_HOURS):
        if attempt_recent:
            return WalAlarmEvaluation(**base)
        return WalAlarmEvaluation(should_remind=True, **base)
    return WalAlarmEvaluation(**base)


async def ensure_wal_guard_schema(db: Any) -> None:
    if db is None:
        return
    conn = db.require_conn()
    if getattr(conn, _STATE_ATTR, False):
        return
    await conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
            scope TEXT PRIMARY KEY,
            last_checkpoint_attempt_at TEXT,
            last_checkpoint_busy INTEGER,
            last_wal_bytes INTEGER,
            last_db_bytes INTEGER,
            alarm_fired INTEGER NOT NULL DEFAULT 0,
            alarm_fired_at TEXT,
            alarm_attempt_at TEXT
        )
        """
    )
    await conn.commit()
    try:
        setattr(conn, _STATE_ATTR, True)
    except Exception:
        pass


async def measure_sqlite_file_sizes(conn: Any) -> tuple[int | None, int | None]:
    """(db_bytes, wal_bytes) for the main database file, or
    (None, None) when the connection is not a file-backed database."""

    try:
        cursor = await conn.execute("PRAGMA database_list")
        rows = await cursor.fetchall()
    except Exception:
        return None, None
    path = ""
    for row in rows:
        if str(_row_get(row, "name", 1) or "") == "main":
            path = str(_row_get(row, "file", 2) or "")
            break
    if not path:
        return None, None
    try:
        db_bytes = os.path.getsize(path)
    except OSError:
        return None, None
    try:
        wal_bytes = os.path.getsize(path + "-wal")
    except OSError:
        wal_bytes = 0
    return db_bytes, wal_bytes


async def attempt_truncate_checkpoint(conn: Any) -> WalCheckpointResult:
    """One bounded wal_checkpoint(TRUNCATE) attempt.

    Returns busy=1 (a safe no-op) whenever a reader is holding the WAL;
    the caller simply retries on the next interval. Non-WAL journal
    modes report busy=None and are skipped.
    """

    try:
        cursor = await conn.execute("PRAGMA journal_mode")
        row = await cursor.fetchone()
        mode = str(_row_get(row, "journal_mode", 0) or "").strip().lower()
    except Exception:
        return WalCheckpointResult()
    if mode != "wal":
        return WalCheckpointResult()
    started = time.monotonic()
    try:
        cursor = await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        row = await cursor.fetchone()
    except Exception:
        log.warning("WAL truncate checkpoint failed safely", exc_info=True)
        return WalCheckpointResult()
    duration = time.monotonic() - started
    if row is None:
        return WalCheckpointResult(attempted=True, duration_seconds=duration)
    return WalCheckpointResult(
        attempted=True,
        busy=_int_or_none(_row_get(row, "busy", 0)),
        log_frames=_int_or_none(_row_get(row, "log", 1)),
        checkpointed_frames=_int_or_none(_row_get(row, "checkpointed", 2)),
        duration_seconds=duration,
    )


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def _load_state(conn: Any) -> dict[str, Any]:
    cursor = await conn.execute(
        f"""
        SELECT last_checkpoint_attempt_at, last_checkpoint_busy,
               last_wal_bytes, last_db_bytes,
               alarm_fired, alarm_fired_at, alarm_attempt_at
        FROM {STATE_TABLE}
        WHERE scope = ?
        """,
        (_STATE_SCOPE,),
    )
    row = await cursor.fetchone()
    if row is None:
        return {}
    return {
        "last_checkpoint_attempt_at": str(_row_get(row, "last_checkpoint_attempt_at", 0) or ""),
        "last_checkpoint_busy": _int_or_none(_row_get(row, "last_checkpoint_busy", 1)),
        "last_wal_bytes": _int_or_none(_row_get(row, "last_wal_bytes", 2)),
        "last_db_bytes": _int_or_none(_row_get(row, "last_db_bytes", 3)),
        "alarm_fired": bool(int(_row_get(row, "alarm_fired", 4) or 0)),
        "alarm_fired_at": str(_row_get(row, "alarm_fired_at", 5) or ""),
        "alarm_attempt_at": str(_row_get(row, "alarm_attempt_at", 6) or ""),
    }


async def _save_state(conn: Any, state: dict[str, Any]) -> None:
    await conn.execute(
        f"""
        INSERT INTO {STATE_TABLE} (
            scope, last_checkpoint_attempt_at, last_checkpoint_busy,
            last_wal_bytes, last_db_bytes,
            alarm_fired, alarm_fired_at, alarm_attempt_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(scope) DO UPDATE SET
            last_checkpoint_attempt_at = excluded.last_checkpoint_attempt_at,
            last_checkpoint_busy = excluded.last_checkpoint_busy,
            last_wal_bytes = excluded.last_wal_bytes,
            last_db_bytes = excluded.last_db_bytes,
            alarm_fired = excluded.alarm_fired,
            alarm_fired_at = excluded.alarm_fired_at,
            alarm_attempt_at = excluded.alarm_attempt_at
        """,
        (
            _STATE_SCOPE,
            state.get("last_checkpoint_attempt_at") or None,
            state.get("last_checkpoint_busy"),
            state.get("last_wal_bytes"),
            state.get("last_db_bytes"),
            1 if state.get("alarm_fired") else 0,
            state.get("alarm_fired_at") or None,
            state.get("alarm_attempt_at") or None,
        ),
    )
    await conn.commit()


def build_wal_alarm_message(evaluation: WalAlarmEvaluation, *, reminder: bool = False) -> str:
    headline = (
        "⚠️ **SniperPlug database files are still past the size line.**"
        if reminder
        else "⚠️ **SniperPlug database files crossed the size line.**"
    )
    lines = [headline, ""]
    for condition in evaluation.conditions:
        lines.append(f"• {condition}.")
    lines.append(
        "The WAL truncate checkpoint runs on its own cadence; if the size "
        "stays past the line, the WAL is being pinned or growth is real."
    )
    return "\n".join(lines)


def build_wal_recovery_message() -> str:
    return (
        "✅ **SniperPlug database files are back under the size line** — "
        "the WAL checkpoint reclaimed the space."
    )


async def maybe_maintain_wal(
    bot: Any,
    db: Any,
    *,
    now: datetime | None = None,
    wal_alert_bytes: int = WAL_ALERT_BYTES,
    db_alert_bytes: int = DB_ALERT_BYTES,
) -> bool:
    """Checkpoint the WAL on cadence and DM the owner past the size line.

    Returns True only when a DM (alarm, reminder, or recovery) was
    actually sent. Never raises.
    """

    if bot is None or db is None:
        return False
    moment = now or _utcnow()
    try:
        await ensure_wal_guard_schema(db)
        conn = db.require_conn()
        state = await _load_state(conn)

        db_bytes, wal_bytes = await measure_sqlite_file_sizes(conn)
        if db_bytes is None:
            return False

        last_attempt = _parse_datetime(state.get("last_checkpoint_attempt_at"))
        checkpoint_due = (
            last_attempt is None
            or moment - last_attempt >= timedelta(minutes=CHECKPOINT_INTERVAL_MINUTES)
        )
        if checkpoint_due:
            result = await attempt_truncate_checkpoint(conn)
            if result.attempted:
                state["last_checkpoint_attempt_at"] = moment.isoformat()
                state["last_checkpoint_busy"] = result.busy
                log.info(
                    "WAL truncate checkpoint attempted busy=%s frames=%s/%s duration_s=%.3f",
                    result.busy,
                    result.checkpointed_frames,
                    result.log_frames,
                    result.duration_seconds,
                )
                # Sizes after the attempt are the alarm's reality.
                db_bytes, wal_bytes = await measure_sqlite_file_sizes(conn)
        state["last_wal_bytes"] = wal_bytes
        state["last_db_bytes"] = db_bytes

        evaluation = evaluate_wal_alarm_snapshot(
            wal_bytes=wal_bytes,
            db_bytes=db_bytes,
            wal_alert_bytes=wal_alert_bytes,
            db_alert_bytes=db_alert_bytes,
            alarm_fired=bool(state.get("alarm_fired")),
            alarm_fired_at=str(state.get("alarm_fired_at") or ""),
            alarm_attempt_at=str(state.get("alarm_attempt_at") or ""),
            now=moment,
        )

        async def persist() -> None:
            await _save_state(conn, state)

        if evaluation.should_fire or evaluation.should_remind:
            state["alarm_attempt_at"] = moment.isoformat()
            await persist()
            sent = await _send_owner_dm(
                bot,
                build_wal_alarm_message(evaluation, reminder=evaluation.should_remind),
            )
            if sent:
                state["alarm_fired"] = True
                state["alarm_fired_at"] = moment.isoformat()
                await persist()
                log.warning(
                    "WAL size %s sent to owner: conditions=%s",
                    "reminder" if evaluation.should_remind else "alert",
                    "; ".join(evaluation.conditions),
                )
            return sent

        if evaluation.should_recover:
            state["alarm_attempt_at"] = moment.isoformat()
            await persist()
            sent = await _send_owner_dm(bot, build_wal_recovery_message())
            if sent:
                state["alarm_fired"] = False
                state["alarm_fired_at"] = ""
                state["alarm_attempt_at"] = ""
                await persist()
                log.info("WAL size recovery note sent to owner")
            return sent

        await persist()
        return False
    except Exception:
        log.warning("WAL guard failed safely", exc_info=True)
        return False
