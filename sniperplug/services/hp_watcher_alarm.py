"""Silent-failure alarm for the HP price-error watcher.

The 2026-12-09 starvation is the reason this exists: for roughly seven
hours every HP watcher cycle completed "successfully" while claiming
zero offers, and the health row kept reading ``healthy`` because health
only recorded that cycles ran. This module watches the failure
*signature* instead:

* the latest cycle summary requested **0 offers** and the
  watcher-maintained ``zero_claim_since`` health clock is older than
  ``ZERO_CLAIM_MINUTES`` while identified products exist, or
* the newest ``offer_checked_at`` across the catalog is older than
  ``STALE_CHECK_MINUTES`` (nothing is being priced at all), or
* the watcher reports ``service_status = degraded`` AND no cycle has
  succeeded for over ``DEGRADED_SUSTAINED_MINUTES``.

The degraded leg is deliberately gated on sustained failure: any
single cycle exception (for example a transient ``database is
locked`` during a deploy) flips the status to ``degraded`` for one
cycle, and on 2026-12-12 that alone fired this alarm while pricing
was landing 280/280 offers with a check 0 minutes old. A degraded
flag next to a recent successful cycle and fresh price checks is a
watcher that already recovered, not an outage.

The zero-claim clock is maintained by the WATCHER, not by this
module: the watcher sees every cycle and writes the
``zero_claim_since`` health key after each successful one (the cycle
start time when a zero-request stretch begins, empty when the latest
cycle claimed offers). This module only *reads* that clock when the
health key exists. The earlier design maintained the clock here,
from the single latest cycle summary visible at each fanout
evaluation — non-zero cycles between evaluations were invisible, so
repeated evaluations landing on normal 0/0 snapshots (nothing due
that second) accumulated a false 10-minute zero-claim and fired
while the watcher was claiming hundreds of offers per minute
(2026-12-15, 2026-12-29). Only when the health key is absent (an
older watcher build that never wrote it) does this module fall back
to maintaining the clock from snapshots in its own state table.

The main bot shares the database with the watcher, so it evaluates this
on its normal fanout cadence and DMs the bot owner — the same delivery
pattern as the Walmart fanout outage alarm in
``walmart_fanout_health``. It fires once per episode, reminds at most
every ``REMIND_HOURS`` while the condition persists, and sends one
recovery note when the signature clears. Everything is best-effort:
a broken alarm must never break the fanout cycle that hosts it.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sniperplug.hp_watcher.storage import PRODUCT_TABLE
from sniperplug.services.walmart_fanout_health import resolve_owner_user_id


log = logging.getLogger("sniperplug.hp_watcher.alarm")

STATE_TABLE = "hp_watcher_alarm_state"
_STATE_SCOPE = "global"
_STATE_ATTR = "_sniperplug_hp_watcher_alarm_ready"

HEALTH_TABLE = "hp_store_watcher_health"

ZERO_CLAIM_MINUTES = 10
STALE_CHECK_MINUTES = 10
# A degraded status only counts toward the signature when no cycle
# has succeeded for this long. It sits above the other two legs
# (10 minutes each) and far above the watcher's normal cycle cadence
# (a successful cycle lands every loop while it is healthy), so one
# transient failed cycle can never reach it, while a watcher that is
# genuinely down crosses it quickly.
DEGRADED_SUSTAINED_MINUTES = 15
REMIND_HOURS = 6
# After a failed DM attempt (Discord hiccup, DMs closed), wait before
# trying again so a broken alert channel cannot spin every cycle.
ALARM_RETRY_MINUTES = 30

_OFFERS_RE = re.compile(r"offers=(\d+)/(\d+)")


@dataclass(frozen=True)
class HPAlarmEvaluation:
    """The alarm decision for one evaluation instant."""

    should_fire: bool = False
    should_remind: bool = False
    should_recover: bool = False
    active: bool = False
    reason: str = ""
    conditions: tuple[str, ...] = ()
    service_status: str = ""
    last_cycle_summary: str = ""
    minutes_since_check: float | None = None
    minutes_zero_claim: float | None = None
    minutes_since_successful_cycle: float | None = None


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


def parse_cycle_requested(summary: str) -> int | None:
    """The requested-offer count from a watcher cycle summary line
    (``... offers=<verified>/<requested> ...``), or None when the
    summary carries no offer counts."""

    match = _OFFERS_RE.search(str(summary or ""))
    if not match:
        return None
    return int(match.group(2))


def evaluate_hp_alarm_snapshot(
    *,
    service_status: str,
    last_cycle_summary: str,
    identified_products: int,
    max_offer_checked_at: str,
    last_successful_cycle_at: str = "",
    zero_claim_since: str,
    alarm_fired: bool,
    alarm_fired_at: str = "",
    alarm_attempt_at: str = "",
    now: datetime,
) -> HPAlarmEvaluation:
    """Pure alarm decision over one loaded snapshot.

    The failure signature is active when any trigger condition holds.
    Fires once per episode, reminds at most every ``REMIND_HOURS``
    while it persists, and reports recovery when it clears after
    having fired. A failed DM attempt is retried no sooner than
    ``ALARM_RETRY_MINUTES`` later.
    """

    conditions: list[str] = []
    status = str(service_status or "").strip().lower()
    identified = int(identified_products or 0)

    minutes_since_check: float | None = None
    last_check = _parse_datetime(max_offer_checked_at)
    if last_check is not None:
        minutes_since_check = max(0.0, (now - last_check).total_seconds() / 60.0)

    minutes_zero_claim: float | None = None
    zero_since = _parse_datetime(zero_claim_since)
    if zero_since is not None:
        minutes_zero_claim = max(0.0, (now - zero_since).total_seconds() / 60.0)

    minutes_since_successful_cycle: float | None = None
    last_success = _parse_datetime(last_successful_cycle_at)
    if last_success is not None:
        minutes_since_successful_cycle = max(
            0.0, (now - last_success).total_seconds() / 60.0
        )

    if status == "degraded" and (
        minutes_since_successful_cycle is None
        or minutes_since_successful_cycle > DEGRADED_SUSTAINED_MINUTES
    ):
        conditions.append(
            "watcher service status is degraded and no cycle has "
            f"succeeded in over {DEGRADED_SUSTAINED_MINUTES} minutes"
        )
    if identified > 0:
        if minutes_since_check is None or minutes_since_check > STALE_CHECK_MINUTES:
            conditions.append(
                "no HP product has been price-checked in over "
                f"{STALE_CHECK_MINUTES} minutes"
            )
        requested = parse_cycle_requested(last_cycle_summary)
        if (
            requested == 0
            and minutes_zero_claim is not None
            and minutes_zero_claim > ZERO_CLAIM_MINUTES
        ):
            conditions.append(
                "watcher cycles have claimed 0 offers for over "
                f"{ZERO_CLAIM_MINUTES} minutes"
            )

    active = bool(conditions)
    base = dict(
        active=active,
        conditions=tuple(conditions),
        service_status=status,
        last_cycle_summary=str(last_cycle_summary or ""),
        minutes_since_check=minutes_since_check,
        minutes_zero_claim=minutes_zero_claim,
        minutes_since_successful_cycle=minutes_since_successful_cycle,
    )
    if not active:
        if alarm_fired:
            return HPAlarmEvaluation(
                should_recover=True, reason="signature cleared after firing", **base
            )
        return HPAlarmEvaluation(reason="signature not present", **base)

    attempt = _parse_datetime(alarm_attempt_at)
    attempt_recent = (
        attempt is not None and now - attempt < timedelta(minutes=ALARM_RETRY_MINUTES)
    )
    if not alarm_fired:
        if attempt_recent:
            return HPAlarmEvaluation(reason="alarm attempt too recent", **base)
        return HPAlarmEvaluation(should_fire=True, reason="signature matched", **base)
    fired_at = _parse_datetime(alarm_fired_at)
    if fired_at is not None and now - fired_at >= timedelta(hours=REMIND_HOURS):
        if attempt_recent:
            return HPAlarmEvaluation(reason="remind attempt too recent", **base)
        return HPAlarmEvaluation(
            should_remind=True, reason="condition persists past remind interval", **base
        )
    return HPAlarmEvaluation(reason="already fired for this episode", **base)


async def ensure_hp_alarm_schema(db: Any) -> None:
    """Create the alarm state table once per live database connection."""

    if db is None:
        return
    conn = db.require_conn()
    if getattr(conn, _STATE_ATTR, False):
        return
    await conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
            scope TEXT PRIMARY KEY,
            alarm_fired INTEGER NOT NULL DEFAULT 0,
            alarm_fired_at TEXT,
            alarm_attempt_at TEXT,
            zero_claim_since TEXT
        )
        """
    )
    await conn.commit()
    try:
        setattr(conn, _STATE_ATTR, True)
    except Exception:
        pass


async def _table_exists(conn: Any, name: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    )
    return await cursor.fetchone() is not None


async def _load_health_value(conn: Any, key: str) -> str:
    value = await _load_health_entry(conn, key)
    return value if value is not None else ""


async def _load_health_entry(conn: Any, key: str) -> str | None:
    """The health value for ``key``, or None when the key has no row.

    Presence matters for ``zero_claim_since``: the watcher writes
    that key on every successful cycle (empty string when the latest
    cycle claimed offers), so an existing row — even an empty one —
    means the watcher-maintained clock governs, while a missing row
    means an older watcher build and the snapshot fallback applies.
    """

    cursor = await conn.execute(
        f"SELECT state_value FROM {HEALTH_TABLE} WHERE state_key = ?",
        (key,),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    return str(_row_get(row, "state_value", 0) or "")


async def _load_state(conn: Any) -> dict[str, Any]:
    cursor = await conn.execute(
        f"""
        SELECT alarm_fired, alarm_fired_at, alarm_attempt_at, zero_claim_since
        FROM {STATE_TABLE}
        WHERE scope = ?
        """,
        (_STATE_SCOPE,),
    )
    row = await cursor.fetchone()
    if row is None:
        return {}
    return {
        "alarm_fired": bool(int(_row_get(row, "alarm_fired", 0) or 0)),
        "alarm_fired_at": str(_row_get(row, "alarm_fired_at", 1) or ""),
        "alarm_attempt_at": str(_row_get(row, "alarm_attempt_at", 2) or ""),
        "zero_claim_since": str(_row_get(row, "zero_claim_since", 3) or ""),
    }


async def _save_state(
    conn: Any,
    *,
    alarm_fired: bool,
    alarm_fired_at: str,
    alarm_attempt_at: str,
    zero_claim_since: str,
) -> None:
    await conn.execute(
        f"""
        INSERT INTO {STATE_TABLE} (
            scope, alarm_fired, alarm_fired_at, alarm_attempt_at, zero_claim_since
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(scope) DO UPDATE SET
            alarm_fired = excluded.alarm_fired,
            alarm_fired_at = excluded.alarm_fired_at,
            alarm_attempt_at = excluded.alarm_attempt_at,
            zero_claim_since = excluded.zero_claim_since
        """,
        (
            _STATE_SCOPE,
            1 if alarm_fired else 0,
            alarm_fired_at or None,
            alarm_attempt_at or None,
            zero_claim_since or None,
        ),
    )
    await conn.commit()


async def _load_snapshot(db: Any) -> dict[str, Any] | None:
    """Load everything the evaluation needs; None when the HP watcher
    has never written health into this database (alarm stays silent)."""

    conn = db.require_conn()
    if not await _table_exists(conn, HEALTH_TABLE):
        return None
    service_status = await _load_health_value(conn, "service_status")
    if not service_status:
        return None
    last_cycle_summary = await _load_health_value(conn, "last_cycle_summary")
    last_successful_cycle_at = await _load_health_value(
        conn, "last_successful_cycle_at"
    )
    watcher_zero_claim_since = await _load_health_entry(conn, "zero_claim_since")
    identified = 0
    max_checked = ""
    if await _table_exists(conn, PRODUCT_TABLE):
        cursor = await conn.execute(
            f"""
            SELECT COUNT(*), MAX(offer_checked_at)
            FROM {PRODUCT_TABLE}
            WHERE sku <> '' AND catalog_entry_id <> ''
            """
        )
        row = await cursor.fetchone()
        if row is not None:
            identified = int(_row_get(row, "COUNT(*)", 0) or 0)
            max_checked = str(_row_get(row, "MAX(offer_checked_at)", 1) or "")
    state = await _load_state(conn)
    return {
        "service_status": service_status,
        "last_cycle_summary": last_cycle_summary,
        "last_successful_cycle_at": last_successful_cycle_at,
        "watcher_zero_claim_since": watcher_zero_claim_since,
        "identified_products": identified,
        "max_offer_checked_at": max_checked,
        "state": state,
    }


def build_hp_alarm_message(evaluation: HPAlarmEvaluation, *, reminder: bool = False) -> str:
    """The owner DM, in plain words."""

    headline = (
        "⚠️ **SniperPlug HP watcher is still not pricing products.**"
        if reminder
        else "⚠️ **SniperPlug HP watcher looks stuck.**"
    )
    lines = [headline, ""]
    for condition in evaluation.conditions:
        lines.append(f"• {condition[:1].upper() + condition[1:]}.")
    if evaluation.minutes_since_check is not None:
        lines.append(
            f"Last price check: {int(evaluation.minutes_since_check)} minutes ago."
        )
    if evaluation.last_cycle_summary:
        lines.append(f"Latest cycle: `{evaluation.last_cycle_summary}`")
    if (
        evaluation.minutes_since_check is not None
        and evaluation.minutes_since_check <= STALE_CHECK_MINUTES
    ):
        # Pricing is demonstrably landing right now; the fired
        # condition is something else (a sustained cycle failure or a
        # zero-claim stretch), so do not claim pricing stopped.
        lines.append(
            "Price checks are still landing, so HP deals can still post — "
            "the condition above is what needs attention."
        )
    else:
        lines.append(
            "Deals from HP will not post until the watcher is pricing again."
        )
    return "\n".join(lines)


def build_hp_recovery_message() -> str:
    return (
        "✅ **SniperPlug HP watcher recovered** — it is price-checking "
        "products again and the failure signature has cleared."
    )


async def _send_owner_dm(bot: Any, text: str) -> bool:
    owner_id = await resolve_owner_user_id(bot)
    if owner_id is None:
        log.warning("HP watcher alarm: could not identify the bot owner; not sent")
        return False
    user = None
    get_user = getattr(bot, "get_user", None)
    if callable(get_user):
        user = get_user(owner_id)
    if user is None:
        fetch_user = getattr(bot, "fetch_user", None)
        if callable(fetch_user):
            user = await fetch_user(owner_id)
    if user is None:
        log.warning("HP watcher alarm: owner user %s unavailable", owner_id)
        return False
    await user.send(text)
    return True


async def maybe_send_hp_watcher_alarm(
    bot: Any,
    db: Any,
    *,
    now: datetime | None = None,
) -> bool:
    """Evaluate the HP watcher failure signature and DM the owner.

    Returns True only when a DM (alarm, reminder, or recovery) was
    actually sent. Never raises: a broken alarm must not break the
    fanout cycle that hosts it.
    """

    if bot is None or db is None:
        return False
    moment = now or _utcnow()
    try:
        await ensure_hp_alarm_schema(db)
        conn = db.require_conn()
        snapshot = await _load_snapshot(db)
        if snapshot is None:
            return False
        state = snapshot["state"]

        # The zero-claim clock comes from the watcher when it
        # maintains one: the health key exists (possibly empty) on
        # every build that writes it per cycle, and the watcher sees
        # every cycle, so its clock cannot miss busy cycles the way
        # snapshot sampling here did. Fall back to maintaining the
        # clock from the latest cycle summary in the state table
        # only when the health key is absent (older watcher build):
        # the first observed zero-request cycle starts it; any cycle
        # that requests offers clears it.
        watcher_zero_claim_since = snapshot.get("watcher_zero_claim_since")
        if watcher_zero_claim_since is not None:
            zero_claim_since = str(watcher_zero_claim_since or "")
        else:
            requested = parse_cycle_requested(snapshot["last_cycle_summary"])
            zero_claim_since = str(state.get("zero_claim_since") or "")
            if requested == 0:
                if not zero_claim_since:
                    zero_claim_since = moment.isoformat()
            elif requested is not None:
                zero_claim_since = ""

        evaluation = evaluate_hp_alarm_snapshot(
            service_status=snapshot["service_status"],
            last_cycle_summary=snapshot["last_cycle_summary"],
            identified_products=snapshot["identified_products"],
            max_offer_checked_at=snapshot["max_offer_checked_at"],
            last_successful_cycle_at=snapshot.get("last_successful_cycle_at", ""),
            zero_claim_since=zero_claim_since,
            alarm_fired=bool(state.get("alarm_fired")),
            alarm_fired_at=str(state.get("alarm_fired_at") or ""),
            alarm_attempt_at=str(state.get("alarm_attempt_at") or ""),
            now=moment,
        )

        alarm_fired = bool(state.get("alarm_fired"))
        alarm_fired_at = str(state.get("alarm_fired_at") or "")
        alarm_attempt_at = str(state.get("alarm_attempt_at") or "")

        async def persist() -> None:
            await _save_state(
                conn,
                alarm_fired=alarm_fired,
                alarm_fired_at=alarm_fired_at,
                alarm_attempt_at=alarm_attempt_at,
                zero_claim_since=zero_claim_since,
            )

        if evaluation.should_fire or evaluation.should_remind:
            # Stamp the attempt before sending so a failing DM channel
            # is retried on the retry cadence, not on every cycle.
            alarm_attempt_at = moment.isoformat()
            await persist()
            sent = await _send_owner_dm(
                bot,
                build_hp_alarm_message(evaluation, reminder=evaluation.should_remind),
            )
            if sent:
                alarm_fired = True
                alarm_fired_at = moment.isoformat()
                await persist()
                log.warning(
                    "HP watcher alarm %s sent to owner: conditions=%s",
                    "reminder" if evaluation.should_remind else "alert",
                    "; ".join(evaluation.conditions),
                )
            return sent

        if evaluation.should_recover:
            alarm_attempt_at = moment.isoformat()
            await persist()
            sent = await _send_owner_dm(bot, build_hp_recovery_message())
            if sent:
                alarm_fired = False
                alarm_fired_at = ""
                alarm_attempt_at = ""
                await persist()
                log.info("HP watcher recovery note sent to owner")
            return sent

        # No transition: still persist the effective zero-claim clock
        # (the watcher-maintained value when there is one, otherwise
        # the snapshot-maintained fallback clock).
        await persist()
        return False
    except Exception:
        log.warning("HP watcher alarm failed safely", exc_info=True)
        return False
