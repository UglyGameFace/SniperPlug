"""Tier-aware backoff for store_offer_failure.

Measured live 2026-12-14: HP's price service fails in bursts (whole
batches at once), and the flat 15-minute failure backoff parked the
whole Tier-1 pool for a quarter hour after each burst. Tier-1
computers with a transient failure now retry in 2 minutes; the chronic
mapping class (HP answered but returned no row for the claimed entry
ID — the unmapped-sibling ceiling) and everything else keep 15.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import aiosqlite

from sniperplug.hp_watcher.storage import (
    PRODUCT_TABLE,
    ensure_hp_watcher_tables,
    store_offer_failure,
)


NOW = datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc)
TRANSIENT_ERROR = (
    "RuntimeError: HP request returned HTTP 503 for "
    "https://www.hp.com/webapp/wcs/stores/servlet/CategorySubCatalog"
)
CHRONIC_ERROR = (
    "HP structured price response omitted the exact claimed product identity"
)


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


async def _seed_product(conn, key, slug, title, current_cents, reference_cents):
    stamp = NOW.isoformat()
    await conn.execute(
        f"""
        INSERT INTO {PRODUCT_TABLE} (
            product_key, product_url, sku, catalog_entry_id, title,
            image_url, first_seen_at, last_seen_at, page_next_check_at,
            offer_next_check_at, current_price_cents, reference_price_cents
        ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            f"https://www.hp.com/us-en/shop/pdp/{slug}",
            f"SKU-{key}",
            f"77{key[-2:]}",
            title,
            stamp, stamp, stamp, stamp,
            current_cents, reference_cents,
        ),
    )


async def _next_check(conn, key) -> datetime:
    cursor = await conn.execute(
        f"SELECT offer_next_check_at FROM {PRODUCT_TABLE} WHERE product_key = ?",
        (key,),
    )
    row = await cursor.fetchone()
    return datetime.fromisoformat(row[0])


async def _seed_all(db, conn) -> None:
    await ensure_hp_watcher_tables(db)
    # Tier-1 computer: $1,500 current / $2,000 reference.
    await _seed_product(
        conn, "hp-product:t1", "hp-omnibook-laptop", "HP OmniBook Laptop",
        150_000, 200_000,
    )
    # Tier-1 by reference price alone (current price missing).
    await _seed_product(
        conn, "hp-product:t1ref", "hp-zbook-laptop", "HP ZBook Laptop",
        None, 250_000,
    )
    # Tier-2 computer: $500.
    await _seed_product(
        conn, "hp-product:t2", "hp-pavilion-laptop", "HP Pavilion Laptop",
        50_000, 60_000,
    )
    # Tier-1 value but a plan, never a computer.
    await _seed_product(
        conn, "hp-product:plan", "hp-3y-onsite-notebook",
        "HP 3y Onsite Notebook", 200_000, 200_000,
    )
    # Tier-1 value but physical (accessory phrase wins classification).
    await _seed_product(
        conn, "hp-product:bag", "hp-laptop-backpack", "HP Laptop Backpack",
        150_000, 150_000,
    )
    await conn.commit()


def test_tier1_transient_failure_retries_in_two_minutes() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed_all(db, conn)

        await store_offer_failure(
            db,
            product_keys=["hp-product:t1", "hp-product:t1ref"],
            error=TRANSIENT_ERROR,
            now=NOW,
        )

        assert await _next_check(conn, "hp-product:t1") == NOW + timedelta(minutes=2)
        assert await _next_check(conn, "hp-product:t1ref") == NOW + timedelta(minutes=2)
        await conn.close()

    asyncio.run(run())


def test_tier1_chronic_mapping_failure_keeps_fifteen_minutes() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed_all(db, conn)

        await store_offer_failure(
            db,
            product_keys=["hp-product:t1"],
            error=CHRONIC_ERROR,
            now=NOW,
        )

        assert await _next_check(conn, "hp-product:t1") == NOW + timedelta(minutes=15)
        await conn.close()

    asyncio.run(run())


def test_non_tier1_failures_keep_fifteen_minutes() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed_all(db, conn)

        await store_offer_failure(
            db,
            product_keys=["hp-product:t2", "hp-product:plan", "hp-product:bag"],
            error=TRANSIENT_ERROR,
            now=NOW,
        )

        for key in ("hp-product:t2", "hp-product:plan", "hp-product:bag"):
            assert await _next_check(conn, key) == NOW + timedelta(minutes=15)
        await conn.close()

    asyncio.run(run())


def test_mixed_batch_splits_delay_per_product() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed_all(db, conn)

        # One batch call, one shared transient error: the Tier-1
        # computer gets 2 minutes, the Tier-2 computer in the same
        # call keeps 15.
        await store_offer_failure(
            db,
            product_keys=["hp-product:t1", "hp-product:t2"],
            error=TRANSIENT_ERROR,
            now=NOW,
        )

        assert await _next_check(conn, "hp-product:t1") == NOW + timedelta(minutes=2)
        assert await _next_check(conn, "hp-product:t2") == NOW + timedelta(minutes=15)

        # Failure bookkeeping is unchanged: counter and error recorded.
        cursor = await conn.execute(
            f"""
            SELECT consecutive_offer_failures, last_error, offer_checked_at
            FROM {PRODUCT_TABLE} WHERE product_key = 'hp-product:t1'
            """
        )
        failures, last_error, checked_at = await cursor.fetchone()
        assert failures == 1
        assert last_error == TRANSIENT_ERROR
        assert checked_at == NOW.isoformat()
        await conn.close()

    asyncio.run(run())
