"""Once-daily HP watcher proof line, DM'd to the owner.

The silent-failure alarm (``hp_watcher_alarm``) fires when the watcher
breaks; this is its quiet counterpart for the days when nothing is
wrong: one line, once a day (~13:00 UTC), proving the HP hunt is
actually running — Tier-1 pool size, median recheck age and the count
of Tier-1 products checked within the last 90 seconds, how many
catalog SKUs HP's price service still does not price, HP events in the
last 24 hours, and the watcher status. If this line ever stops
arriving or its numbers drift, that is visible without anyone having
to ask whether the scanner still works.

Delivery reuses the alarm's owner-DM path and a date-dedup state row.
Best-effort by contract: it never raises and never sends twice in a
day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import statistics
from typing import Any

from sniperplug.hp_watcher.price_error_service import classify_hp_product
from sniperplug.hp_watcher.storage import HEALTH_TABLE, OFFER_TABLE, PRODUCT_TABLE
from sniperplug.services.hp_watcher_alarm import _send_owner_dm
from sniperplug.services.verified_retailer_events import EVENT_TABLE


log = logging.getLogger("sniperplug.hp_daily_proof")

STATE_TABLE = "hp_daily_proof_state"
_STATE_SCOPE = "global"
_STATE_ATTR = "_sniperplug_hp_daily_proof_ready"

SEND_HOUR_UTC = 13
ATTEMPT_RETRY_MINUTES = 30
TIER1_FLOOR_CENTS = 100_000

#: A Tier-1 product counts as "fresh" when its last offer check landed
#: within this window. The median age alone misleads: a snapshot taken
#: minutes after an HP price-service failure burst (whole batches
#: failing, products parked on failure backoff) reads like a scanner
#: slowdown even though the pool recovers to seconds-level ages. The
#: fresh count shows the split directly.
TIER1_FRESH_WINDOW_SECONDS = 90.0

#: SKUs covered by the Add-1 page-price watch. That add was stopped on
#: measured evidence (2026-12-11): HP product pages carry no usable
#: price for the API-unpriced set — the page's own structured price
#: state is zero/absent and real prices load client-side from the same
#: price service that refuses those IDs — so the page watch covers 0
#: SKUs and this line reports the unpriced count standing alone.
PAGE_WATCH_COVERED_SKUS = 0


@dataclass(frozen=True)
class HPDailyProof:
    service_status: str = ""
    tier1_pool: int = 0
    tier1_median_recheck_seconds: float | None = None
    tier1_fresh_90s: int = 0
    api_unpriced_skus: int = 0
    page_watch_covered_skus: int = PAGE_WATCH_COVERED_SKUS
    hp_events_24h: int = 0

    def line(self) -> str:
        status = self.service_status or "unknown"
        if self.tier1_median_recheck_seconds is None:
            median_text = "n/a"
        elif self.tier1_median_recheck_seconds < 120:
            median_text = f"{int(round(self.tier1_median_recheck_seconds))}s"
        else:
            median_text = f"{self.tier1_median_recheck_seconds / 60.0:.1f}m"
        return (
            f"HP daily: watcher {status} • Tier-1 pool {self.tier1_pool}, "
            f"median recheck {median_text} • Tier-1 fresh "
            f"{self.tier1_fresh_90s}/{self.tier1_pool} (90s) • "
            f"API-unpriced SKUs "
            f"{self.api_unpriced_skus} (page watch covers "
            f"{self.page_watch_covered_skus}) • HP events 24h: "
            f"{self.hp_events_24h}"
        )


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


async def _table_exists(conn: Any, name: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    )
    return await cursor.fetchone() is not None


async def ensure_daily_proof_schema(db: Any) -> None:
    if db is None:
        return
    conn = db.require_conn()
    if getattr(conn, _STATE_ATTR, False):
        return
    await conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {STATE_TABLE} (
            scope TEXT PRIMARY KEY,
            last_sent_date TEXT,
            last_sent_at TEXT,
            last_attempt_at TEXT,
            last_line TEXT
        )
        """
    )
    await conn.commit()
    try:
        setattr(conn, _STATE_ATTR, True)
    except Exception:
        pass


async def compute_hp_daily_proof(
    db: Any,
    *,
    now: datetime,
    tier1_floor_cents: int = TIER1_FLOOR_CENTS,
) -> HPDailyProof | None:
    """Assemble the proof from live tables; None when the HP watcher
    has never written health into this database (stay silent)."""

    conn = db.require_conn()
    if not await _table_exists(conn, HEALTH_TABLE):
        return None
    cursor = await conn.execute(
        f"SELECT state_value FROM {HEALTH_TABLE} WHERE state_key = 'service_status'"
    )
    row = await cursor.fetchone()
    service_status = str(_row_get(row, "state_value", 0) or "") if row else ""
    if not service_status:
        return None
    if not await _table_exists(conn, PRODUCT_TABLE):
        return None

    cursor = await conn.execute(
        f"""
        SELECT product_url, title, sku, current_price_cents,
               reference_price_cents, offer_checked_at
        FROM {PRODUCT_TABLE}
        WHERE sku <> '' AND catalog_entry_id <> ''
        """
    )
    rows = await cursor.fetchall()

    priced_skus: set[str] = set()
    if await _table_exists(conn, OFFER_TABLE):
        cursor = await conn.execute(f"SELECT DISTINCT sku FROM {OFFER_TABLE}")
        priced_skus = {
            str(_row_get(item, "sku", 0) or "") for item in await cursor.fetchall()
        }

    all_skus: set[str] = set()
    tier1_pool = 0
    tier1_ages: list[float] = []
    tier1_fresh_90s = 0
    for item in rows:
        url = str(_row_get(item, "product_url", 0) or "")
        title = str(_row_get(item, "title", 1) or "")
        sku = str(_row_get(item, "sku", 2) or "")
        if sku:
            all_skus.add(sku)
        current = _row_get(item, "current_price_cents", 3)
        reference = _row_get(item, "reference_price_cents", 4)
        value = max(int(current or 0), int(reference or 0))
        if value < int(tier1_floor_cents):
            continue
        if classify_hp_product(title, url) != "computer":
            continue
        tier1_pool += 1
        checked = _parse_datetime(_row_get(item, "offer_checked_at", 5))
        if checked is not None:
            age = max(0.0, (now - checked).total_seconds())
            tier1_ages.append(age)
            if age <= TIER1_FRESH_WINDOW_SECONDS:
                tier1_fresh_90s += 1

    events_24h = 0
    if await _table_exists(conn, EVENT_TABLE):
        cutoff = (now - timedelta(hours=24)).isoformat()
        cursor = await conn.execute(
            f"""
            SELECT COUNT(*) FROM {EVENT_TABLE}
            WHERE retailer = 'hp' AND first_seen_at >= ?
            """,
            (cutoff,),
        )
        count_row = await cursor.fetchone()
        events_24h = int(_row_get(count_row, "COUNT(*)", 0) or 0)

    return HPDailyProof(
        service_status=service_status,
        tier1_pool=tier1_pool,
        tier1_median_recheck_seconds=(
            float(statistics.median(tier1_ages)) if tier1_ages else None
        ),
        tier1_fresh_90s=tier1_fresh_90s,
        api_unpriced_skus=len(all_skus - priced_skus),
        hp_events_24h=events_24h,
    )


async def _load_state(conn: Any) -> dict[str, str]:
    cursor = await conn.execute(
        f"""
        SELECT last_sent_date, last_attempt_at
        FROM {STATE_TABLE}
        WHERE scope = ?
        """,
        (_STATE_SCOPE,),
    )
    row = await cursor.fetchone()
    if row is None:
        return {}
    return {
        "last_sent_date": str(_row_get(row, "last_sent_date", 0) or ""),
        "last_attempt_at": str(_row_get(row, "last_attempt_at", 1) or ""),
    }


async def _save_state(
    conn: Any,
    *,
    last_sent_date: str,
    last_sent_at: str,
    last_attempt_at: str,
    last_line: str,
) -> None:
    await conn.execute(
        f"""
        INSERT INTO {STATE_TABLE} (
            scope, last_sent_date, last_sent_at, last_attempt_at, last_line
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(scope) DO UPDATE SET
            last_sent_date = excluded.last_sent_date,
            last_sent_at = excluded.last_sent_at,
            last_attempt_at = excluded.last_attempt_at,
            last_line = excluded.last_line
        """,
        (
            _STATE_SCOPE,
            last_sent_date or None,
            last_sent_at or None,
            last_attempt_at or None,
            last_line or None,
        ),
    )
    await conn.commit()


async def maybe_send_hp_daily_proof(
    bot: Any,
    db: Any,
    *,
    now: datetime | None = None,
) -> bool:
    """Send today's one-line HP proof once, at/after SEND_HOUR_UTC.

    Returns True only when the DM was actually sent. Never raises.
    """

    if bot is None or db is None:
        return False
    moment = now or _utcnow()
    try:
        if moment.hour < SEND_HOUR_UTC:
            return False
        await ensure_daily_proof_schema(db)
        conn = db.require_conn()
        state = await _load_state(conn)
        today = moment.date().isoformat()
        if state.get("last_sent_date") == today:
            return False
        attempt = _parse_datetime(state.get("last_attempt_at"))
        if attempt is not None and moment - attempt < timedelta(
            minutes=ATTEMPT_RETRY_MINUTES
        ):
            return False

        proof = await compute_hp_daily_proof(db, now=moment)
        if proof is None:
            return False
        line = proof.line()

        await _save_state(
            conn,
            last_sent_date=state.get("last_sent_date", ""),
            last_sent_at="",
            last_attempt_at=moment.isoformat(),
            last_line=line,
        )
        sent = await _send_owner_dm(bot, f"📊 **{line}**")
        if not sent:
            return False
        await _save_state(
            conn,
            last_sent_date=today,
            last_sent_at=moment.isoformat(),
            last_attempt_at=moment.isoformat(),
            last_line=line,
        )
        log.info("HP daily proof sent: %s", line)
        return True
    except Exception:
        log.warning("HP daily proof failed safely", exc_info=True)
        return False
