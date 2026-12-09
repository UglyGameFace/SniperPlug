from __future__ import annotations

import asyncio
import json

import aiosqlite

from sniperplug.hp_watcher.client import HTTPDocument
from sniperplug.hp_watcher.config import HPWatcherSettings
from sniperplug.hp_watcher.price_error_service import HPPriceErrorWatcherService
from sniperplug.hp_watcher.storage import (
    OFFER_TABLE,
    PRODUCT_TABLE,
    CatalogProduct,
    ensure_hp_watcher_tables,
)
from sniperplug.services.verified_retailer_events import EVENT_TABLE


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


class FakePriceClient:
    """Answers like HP's price service: one row per requested entry ID,
    priced for whichever variant SKU the family currently maps to."""

    def __init__(self, rows):
        self.rows = rows
        self.calls: list[tuple[list[str], bool]] = []

    async def fetch_price_batch(self, product_ids, *, cache_bust=False):
        self.calls.append((list(product_ids), bool(cache_bust)))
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


def _product(key, sku, entry_id, title, url):
    return CatalogProduct(
        product_key=key,
        product_url=url,
        sku=sku,
        catalog_entry_id=entry_id,
        title=title,
        image_url="",
    )


LAPTOP_URL = "https://www.hp.com/us-en/shop/pdp/hp-omnibook-5-laptop-16"


async def _insert(conn, product, *, price_cents, checked_at, next_check_at) -> None:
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
            checked_at,
            checked_at,
            checked_at,
            checked_at,
            next_check_at,
            price_cents,
            price_cents,
        ),
    )


async def _offer_state(conn, product_key):
    cursor = await conn.execute(
        f"SELECT current_price_cents FROM {OFFER_TABLE} WHERE product_key = ?",
        (product_key,),
    )
    return await cursor.fetchone()


async def _failures(conn, product_key) -> int:
    cursor = await conn.execute(
        f"SELECT consecutive_offer_failures FROM {PRODUCT_TABLE} WHERE product_key = ?",
        (product_key,),
    )
    row = await cursor.fetchone()
    return int(row[0])


def _service(db) -> HPPriceErrorWatcherService:
    return HPPriceErrorWatcherService(db, HPWatcherSettings())


def test_family_answer_is_attributed_to_the_mapped_sibling() -> None:
    """Live mechanism (2026-12-09): one entry ID is a whole family and HP
    returns one row for the variant it currently maps to that ID. The
    claimed representative is usually a different sibling — the answer must
    land on the sibling whose exact (entry ID, SKU) pair it carries."""

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = "2026-12-09T00:00:00+00:00"

        rep = _product(
            "hp-product:fam-rep", "AAAA111", "4001",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-a",
        )
        mapped = _product(
            "hp-product:fam-mapped", "BBBB222", "4001",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-b",
        )
        await _insert(conn, rep, price_cents=800000, checked_at=old, next_check_at=old)
        await _insert(conn, mapped, price_cents=None, checked_at=old, next_check_at=old)
        await conn.commit()

        client = FakePriceClient(
            [
                {
                    "productId": "4001",
                    "partNumber": "BBBB222#ABA",
                    "price": 5000.0,
                    "lPrice": 9000.0,
                    "inStock": True,
                    "canAddToCart": True,
                }
            ]
        )
        requested, verified, failures, events, _confirmations = await _service(
            db
        )._process_offers(client)

        # One family = one request, even though two products were claimed.
        assert requested == 1
        assert client.calls[0][0] == ["4001"]
        assert verified == 1
        assert failures == 0
        assert events == 0
        # The price landed on the mapped sibling, exactly.
        state = await _offer_state(conn, mapped.product_key)
        assert state is not None and int(state[0]) == 500000
        # The representative was covered by the family answer — no failure,
        # no phantom price of its own.
        assert await _offer_state(conn, rep.product_key) is None
        assert await _failures(conn, rep.product_key) == 0
        assert await _failures(conn, mapped.product_key) == 0
        await conn.close()

    asyncio.run(run())


def test_returned_variant_not_in_catalog_is_ignored_without_failure() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = "2026-12-09T00:00:00+00:00"

        solo = _product(
            "hp-product:fam-solo", "CCCC333", "4002",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-c",
        )
        await _insert(conn, solo, price_cents=700000, checked_at=old, next_check_at=old)
        await conn.commit()

        client = FakePriceClient(
            [
                {
                    "productId": "4002",
                    "partNumber": "ZZZZ999#ABA",
                    "price": 6500.0,
                    "lPrice": 6500.0,
                    "inStock": True,
                    "canAddToCart": True,
                }
            ]
        )
        requested, verified, failures, events, _ = await _service(db)._process_offers(client)
        assert requested == 1
        assert verified == 0
        assert failures == 0
        assert events == 0
        assert await _offer_state(conn, solo.product_key) is None
        assert await _failures(conn, solo.product_key) == 0
        await conn.close()

    asyncio.run(run())


def test_family_with_no_answer_at_all_still_fails_the_representative() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = "2026-12-09T00:00:00+00:00"

        solo = _product(
            "hp-product:fam-silent", "DDDD444", "4003",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-d",
        )
        await _insert(conn, solo, price_cents=700000, checked_at=old, next_check_at=old)
        await conn.commit()

        client = FakePriceClient([])
        requested, verified, failures, events, _ = await _service(db)._process_offers(client)
        assert requested == 1
        assert verified == 0
        assert failures == 1
        assert events == 0
        assert await _failures(conn, solo.product_key) == 1
        await conn.close()

    asyncio.run(run())


def test_attributed_price_error_publishes_for_the_mapped_sibling(monkeypatch) -> None:
    """The full gate stack still applies to an attributed price error:
    exact pair match, 69% floor against a >=$200 trusted reference, and the
    independent cache-busted confirmation — for the sibling, not the
    claimed representative."""

    async def run() -> None:
        async def no_sleep(_delay):
            return None

        monkeypatch.setattr("sniperplug.hp_watcher.service.asyncio.sleep", no_sleep)
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = "2026-12-09T00:00:00+00:00"

        rep = _product(
            "hp-product:fam-err-rep", "EEEE555", "4004",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-e",
        )
        mapped = _product(
            "hp-product:fam-err-mapped", "FFFF666", "4004",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-f",
        )
        await _insert(conn, rep, price_cents=800000, checked_at=old, next_check_at=old)
        await _insert(conn, mapped, price_cents=None, checked_at=old, next_check_at=old)
        await conn.commit()

        client = FakePriceClient(
            [
                {
                    "productId": "4004",
                    "partNumber": "FFFF666#ABA",
                    "price": 100.0,
                    "lPrice": 2000.0,
                    "inStock": True,
                    "canAddToCart": True,
                }
            ]
        )
        requested, verified, failures, events, confirmations = await _service(
            db
        )._process_offers(client)
        assert requested == 1
        assert verified == 1
        assert failures == 0
        assert confirmations == 1
        assert events == 1
        # The confirmation re-requested the family ID cache-busted.
        assert client.calls[-1] == (["4004"], True)
        cursor = await conn.execute(
            f"SELECT product_key FROM {EVENT_TABLE} WHERE retailer = 'hp'"
        )
        rows = await cursor.fetchall()
        assert [row[0] for row in rows] == [mapped.product_key]
        await conn.close()

    asyncio.run(run())


def test_plan_sibling_answer_is_never_recorded() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = "2026-12-09T00:00:00+00:00"

        computer = _product(
            "hp-product:fam-plan-rep", "GGGG777", "4005",
            "HP OmniBook 5 Laptop Next Gen AI 16", LAPTOP_URL + "-g",
        )
        plan = _product(
            "hp-product:fam-plan", "U85JLE", "4005",
            "HP 3y Onsite Notebook",
            "https://www.hp.com/us-en/shop/pdp/hp-3y-premium-onsite-notebook-p-u85jle-1",
        )
        await _insert(conn, computer, price_cents=800000, checked_at=old, next_check_at=old)
        await _insert(conn, plan, price_cents=100000, checked_at=old, next_check_at=old)
        await conn.commit()

        client = FakePriceClient(
            [
                {
                    "productId": "4005",
                    "partNumber": "U85JLE#ABA",
                    "price": 50.0,
                    "lPrice": 1000.0,
                    "inStock": True,
                    "canAddToCart": True,
                }
            ]
        )
        _requested, verified, _failures, events, _ = await _service(db)._process_offers(client)
        assert verified == 0
        assert events == 0
        assert await _offer_state(conn, plan.product_key) is None
        await conn.close()

    asyncio.run(run())
