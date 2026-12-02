"""Bounded online watchlist for external deal-post intake items.

Owner-approved 2026-12-01: every intaken item (Tier A and Tier B) goes
on a 24–48h high-frequency online watchlist. Rechecks run through the
existing exact verification path (``verify_single_exact_item``), so if
the online price later drops, the item is stored and observed by the
normal exact lanes and can upgrade to a proven deal with no new sender.

Bounds (the Turso budget is owed a diet, so this stays tiny):

* at most ``WATCHLIST_MAX_ITEMS`` rows (default 200); adding beyond the
  cap evicts the earliest-expiring row;
* one row per item — re-intake refreshes the claim, never duplicates;
* expiry 48h after intake (``WATCHLIST_TTL_HOURS``); expired rows are
  pruned by the recheck loop and on read;
* a due item is rechecked at most once per ``RECHECK_INTERVAL_HOURS``
  (default 6h) and at most ``RECHECK_BATCH`` items per loop cycle.

Storage cost: ≤200 small rows, one upsert per intake, one update per
recheck. No new reads on the hot autoscan paths.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger("sniperplug.deal_post_watchlist")

WATCHLIST_TABLE = "deal_post_watchlist"
WATCHLIST_MAX_ITEMS = 200
WATCHLIST_TTL_HOURS = 48
RECHECK_INTERVAL_HOURS = 6
RECHECK_BATCH = 5


@dataclass(frozen=True)
class WatchlistEntry:
    item_id: str
    retailer: str
    claimed_price_cents: int | None
    claim_type: str
    source: str
    title: str
    online_price_cents: int | None
    added_at: str
    expires_at: str
    last_checked_at: str | None
    check_count: int


async def ensure_watchlist_table(db: Any) -> None:
    conn = db.require_conn()
    await conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {WATCHLIST_TABLE} (
            item_id TEXT PRIMARY KEY,
            retailer TEXT NOT NULL DEFAULT 'walmart',
            claimed_price_cents INTEGER,
            claim_type TEXT NOT NULL DEFAULT 'online',
            source TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            online_price_cents INTEGER,
            added_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            last_checked_at TEXT,
            check_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    await conn.commit()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


async def watchlist_count(db: Any) -> int:
    await ensure_watchlist_table(db)
    conn = db.require_conn()
    cursor = await conn.execute(f"SELECT COUNT(*) FROM {WATCHLIST_TABLE}")
    row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def add_to_watchlist(
    db: Any,
    *,
    item_id: str,
    retailer: str = "walmart",
    claimed_price_cents: int | None = None,
    claim_type: str = "online",
    source: str = "",
    title: str = "",
    online_price_cents: int | None = None,
    now: datetime | None = None,
    ttl_hours: int = WATCHLIST_TTL_HOURS,
    max_items: int = WATCHLIST_MAX_ITEMS,
) -> bool:
    """Insert or refresh one item. Returns False only without a database."""

    if db is None:
        return False
    clean_id = str(item_id or "").strip()
    if not clean_id:
        return False
    now = now or datetime.now(timezone.utc)
    await ensure_watchlist_table(db)
    conn = db.require_conn()
    cursor = await conn.execute(
        f"SELECT COUNT(*) FROM {WATCHLIST_TABLE} WHERE item_id = ?",
        (clean_id,),
    )
    row = await cursor.fetchone()
    exists = bool(row and row[0])
    if not exists:
        total = await watchlist_count(db)
        if total >= max_items:
            # Evict the earliest-expiring row to stay inside the cap.
            await conn.execute(
                f"DELETE FROM {WATCHLIST_TABLE} WHERE item_id IN "
                f"(SELECT item_id FROM {WATCHLIST_TABLE} "
                "ORDER BY expires_at ASC LIMIT 1)"
            )
    expires = now + timedelta(hours=ttl_hours)
    await conn.execute(
        f"""
        INSERT INTO {WATCHLIST_TABLE}
            (item_id, retailer, claimed_price_cents, claim_type, source,
             title, online_price_cents, added_at, expires_at,
             last_checked_at, check_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0)
        ON CONFLICT(item_id) DO UPDATE SET
            retailer = excluded.retailer,
            claimed_price_cents = excluded.claimed_price_cents,
            claim_type = excluded.claim_type,
            source = excluded.source,
            title = excluded.title,
            online_price_cents = excluded.online_price_cents,
            expires_at = excluded.expires_at
        """,
        (
            clean_id,
            retailer,
            claimed_price_cents,
            claim_type,
            source,
            title,
            online_price_cents,
            now.isoformat(),
            expires.isoformat(),
        ),
    )
    await conn.commit()
    return True


async def prune_expired_watchlist(
    db: Any, *, now: datetime | None = None
) -> int:
    if db is None:
        return 0
    now = now or datetime.now(timezone.utc)
    await ensure_watchlist_table(db)
    conn = db.require_conn()
    cursor = await conn.execute(
        f"SELECT item_id, expires_at FROM {WATCHLIST_TABLE}"
    )
    rows = await cursor.fetchall()
    expired = [
        str(row[0])
        for row in rows
        if (_parse_dt(row[1]) or now) <= now
    ]
    for item_id in expired:
        await conn.execute(
            f"DELETE FROM {WATCHLIST_TABLE} WHERE item_id = ?", (item_id,)
        )
    if expired:
        await conn.commit()
    return len(expired)


async def list_due_watchlist(
    db: Any,
    *,
    now: datetime | None = None,
    interval_hours: int = RECHECK_INTERVAL_HOURS,
    limit: int = RECHECK_BATCH,
) -> list[WatchlistEntry]:
    """Unexpired items whose last recheck is older than the interval."""

    if db is None:
        return []
    now = now or datetime.now(timezone.utc)
    await prune_expired_watchlist(db, now=now)
    await ensure_watchlist_table(db)
    conn = db.require_conn()
    cursor = await conn.execute(
        f"SELECT item_id, retailer, claimed_price_cents, claim_type, source, "
        f"title, online_price_cents, added_at, expires_at, last_checked_at, "
        f"check_count FROM {WATCHLIST_TABLE} ORDER BY expires_at ASC"
    )
    rows = await cursor.fetchall()
    due: list[WatchlistEntry] = []
    for row in rows:
        last_checked = _parse_dt(row[9])
        if last_checked is not None and now - last_checked < timedelta(
            hours=interval_hours
        ):
            continue
        due.append(
            WatchlistEntry(
                item_id=str(row[0]),
                retailer=str(row[1] or "walmart"),
                claimed_price_cents=row[2],
                claim_type=str(row[3] or "online"),
                source=str(row[4] or ""),
                title=str(row[5] or ""),
                online_price_cents=row[6],
                added_at=str(row[7] or ""),
                expires_at=str(row[8] or ""),
                last_checked_at=row[9],
                check_count=int(row[10] or 0),
            )
        )
        if len(due) >= limit:
            break
    return due


async def mark_watchlist_checked(
    db: Any,
    *,
    item_id: str,
    online_price_cents: int | None = None,
    now: datetime | None = None,
) -> None:
    if db is None:
        return
    now = now or datetime.now(timezone.utc)
    await ensure_watchlist_table(db)
    conn = db.require_conn()
    await conn.execute(
        f"UPDATE {WATCHLIST_TABLE} SET last_checked_at = ?, "
        "check_count = check_count + 1, online_price_cents = ? "
        "WHERE item_id = ?",
        (now.isoformat(), online_price_cents, str(item_id)),
    )
    await conn.commit()
