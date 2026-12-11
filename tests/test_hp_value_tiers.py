from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json

import aiosqlite

from sniperplug.hp_watcher.client import HTTPDocument
from sniperplug.hp_watcher.config import HPWatcherSettings
from sniperplug.hp_watcher.price_error_service import (
    HPPriceErrorWatcherService,
    claim_price_error_offer_batch,
)
from sniperplug.hp_watcher.storage import (
    PRODUCT_TABLE,
    CatalogProduct,
    ensure_hp_watcher_tables,
)


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


class FakePriceClient:
    def __init__(self, rows):
        self.rows = rows

    async def fetch_price_batch(self, product_ids, *, cache_bust=False):
        wanted = {str(value) for value in product_ids}
        payload = {
            "priceData": [
                row for row in self.rows if str(row["productId"]) in wanted
            ]
        }
        return HTTPDocument(
            url="https://www.hp.com/test-price",
            status=200,
            text=json.dumps(payload),
        )


def _laptop(key, sku, entry_id, slug):
    return CatalogProduct(
        product_key=key,
        product_url=f"https://www.hp.com/us-en/shop/pdp/hp-omnibook-5-laptop-16-{slug}",
        sku=sku,
        catalog_entry_id=entry_id,
        title="HP OmniBook 5 Laptop Next Gen AI 16",
        image_url="",
    )


async def _insert(conn, product, *, price_cents, when) -> None:
    await conn.execute(
        f"""
        INSERT INTO {PRODUCT_TABLE} (
            product_key, product_url, sku, catalog_entry_id, title, image_url,
            first_seen_at, last_seen_at, page_next_check_at, offer_checked_at,
            offer_next_check_at, current_price_cents, reference_price_cents
        ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            product.product_key,
            product.product_url,
            product.sku,
            product.catalog_entry_id,
            product.title,
            when,
            when,
            when,
            when,
            when,
            price_cents,
            price_cents,
        ),
    )


def test_tier2_is_claimed_even_when_tier1_is_fully_due() -> None:
    """Tier 1 claims first but is capped inside the protected lane, so
    Tier-2 computers keep protected slots; the rest of the batch then
    backfills with Tier-1 overflow through the background query."""

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        now = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=1)).isoformat()

        tier1 = []
        for index in range(100):
            product = _laptop(
                f"hp-product:t1-{index}", f"T1{index:05d}", str(50000 + index), f"t1-{index}"
            )
            tier1.append(product)
            await _insert(conn, product, price_cents=200000, when=old)
        tier2 = []
        for index in range(5):
            product = _laptop(
                f"hp-product:t2-{index}", f"T2{index:05d}", str(60000 + index), f"t2-{index}"
            )
            tier2.append(product)
            await _insert(conn, product, price_cents=50000, when=old)
        await conn.commit()

        claimed = await claim_price_error_offer_batch(
            db,
            limit=80,
            minimum_reference_price=200.0,
            tier1_min_reference_price=1000.0,
            now=now,
        )
        claimed_keys = [product.product_key for product in claimed]
        assert len(claimed) == 80
        # Tier 1 leads, capped at three quarters of the 60 protected slots.
        assert claimed_keys[:45] == [p.product_key for p in tier1[:45]]
        # Every Tier-2 computer is claimed despite Tier 1 being fully due.
        for product in tier2:
            assert product.product_key in claimed_keys
        await conn.close()

    asyncio.run(run())


def test_tier1_only_claim_returns_only_tier1_computers() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        now = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=1)).isoformat()

        tier1 = [
            _laptop(f"hp-product:o1-{i}", f"O1{ i:05d}", str(70000 + i), f"o1-{i}")
            for i in range(3)
        ]
        tier2 = [
            _laptop(f"hp-product:o2-{i}", f"O2{i:05d}", str(71000 + i), f"o2-{i}")
            for i in range(3)
        ]
        for product in tier1:
            await _insert(conn, product, price_cents=150000, when=old)
        for product in tier2:
            await _insert(conn, product, price_cents=30000, when=old)
        mouse = CatalogProduct(
            product_key="hp-product:o-mouse",
            product_url="https://www.hp.com/us-en/shop/pdp/hp-wireless-mouse",
            sku="MOU777",
            catalog_entry_id="72000",
            title="HP Wireless Mouse",
            image_url="",
        )
        await _insert(conn, mouse, price_cents=5000, when=old)
        await conn.commit()

        claimed = await claim_price_error_offer_batch(
            db,
            limit=200,
            minimum_reference_price=200.0,
            tier1_min_reference_price=1000.0,
            tier1_only=True,
            now=now,
        )
        assert [p.product_key for p in claimed] == [p.product_key for p in tier1]
        await conn.close()

    asyncio.run(run())


def test_tier_reschedule_intervals_split_by_value() -> None:
    """A processed Tier-1 computer is rescheduled on the tight (45s)
    cadence; a Tier-2 computer on the slower Tier-2 cadence (180s)."""

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = "2026-12-09T00:00:00+00:00"

        tier1 = _laptop("hp-product:r-t1", "RT10001", "80001", "r-t1")
        tier2 = _laptop("hp-product:r-t2", "RT20002", "80002", "r-t2")
        await _insert(conn, tier1, price_cents=200000, when=old)
        await _insert(conn, tier2, price_cents=50000, when=old)
        await conn.commit()

        client = FakePriceClient(
            [
                {
                    "productId": "80001",
                    "partNumber": "RT10001#ABA",
                    "price": 2000.0,
                    "lPrice": 2000.0,
                    "inStock": True,
                    "canAddToCart": True,
                },
                {
                    "productId": "80002",
                    "partNumber": "RT20002#ABA",
                    "price": 500.0,
                    "lPrice": 500.0,
                    "inStock": True,
                    "canAddToCart": True,
                },
            ]
        )
        settings = HPWatcherSettings(
            big_ticket_offer_interval_seconds=45,
            tier2_offer_interval_seconds=180,
            normal_offer_interval_minutes=30,
        )
        service = HPPriceErrorWatcherService(db, settings)
        started = datetime.now(timezone.utc)
        requested, verified, failures, events, _ = await service._process_claimed_offers(
            client, [tier1, tier2]
        )
        assert (requested, verified, failures, events) == (2, 2, 0, 0)

        async def next_check(key):
            cursor = await conn.execute(
                f"SELECT offer_next_check_at FROM {PRODUCT_TABLE} WHERE product_key = ?",
                (key,),
            )
            row = await cursor.fetchone()
            return datetime.fromisoformat(row[0])

        t1_next = await next_check(tier1.product_key)
        t2_next = await next_check(tier2.product_key)
        assert started + timedelta(seconds=30) <= t1_next <= started + timedelta(seconds=75)
        assert started + timedelta(seconds=150) <= t2_next <= started + timedelta(seconds=215)
        await conn.close()

    asyncio.run(run())
