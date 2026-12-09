from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import aiosqlite

from sniperplug.hp_watcher.parser import HPPriceOffer
from sniperplug.hp_watcher.price_error_service import (
    claim_price_error_offer_batch,
    classify_hp_product,
    is_big_ticket_price_error,
    is_big_ticket_product,
    is_computer_product,
    is_service_plan_product,
    reschedule_products,
)
from sniperplug.hp_watcher.storage import PRODUCT_TABLE, CatalogProduct, ensure_hp_watcher_tables


BIG_PRODUCT = CatalogProduct(
    product_key="hp-product:big",
    product_url="https://www.hp.com/us-en/shop/pdp/hp-omnibook-big-ticket-laptop",
    sku="BIG123",
    catalog_entry_id="1001",
    title="HP OmniBook Big Ticket Test Laptop",
    image_url="",
)
CHEAP_PRODUCT = CatalogProduct(
    product_key="hp-product:cheap",
    product_url="https://www.hp.com/us-en/shop/pdp/hp-cheap-test",
    sku="CHEAP123",
    catalog_entry_id="1002",
    title="HP Cheap Test",
    image_url="",
)


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


def test_69_percent_big_ticket_drop_qualifies_as_price_error() -> None:
    offer = HPPriceOffer(
        product_id=BIG_PRODUCT.catalog_entry_id,
        part_number=BIG_PRODUCT.sku,
        sku=BIG_PRODUCT.sku,
        current_price=299.0,
        msrp_price=1000.0,
        in_stock=True,
        can_add_to_cart=True,
    )
    assert is_big_ticket_product(
        BIG_PRODUCT,
        offer,
        minimum_reference_price=200.0,
    ) is True
    assert is_big_ticket_price_error(
        BIG_PRODUCT,
        offer,
        minimum_reference_price=200.0,
        minimum_discount_percent=69,
    ) is True


def test_cheap_76_percent_accessory_drop_is_not_big_ticket() -> None:
    offer = HPPriceOffer(
        product_id=CHEAP_PRODUCT.catalog_entry_id,
        part_number=CHEAP_PRODUCT.sku,
        sku=CHEAP_PRODUCT.sku,
        current_price=12.99,
        msrp_price=54.99,
        in_stock=True,
        can_add_to_cart=True,
    )
    assert is_big_ticket_product(
        CHEAP_PRODUCT,
        offer,
        minimum_reference_price=200.0,
    ) is False
    assert is_big_ticket_price_error(
        CHEAP_PRODUCT,
        offer,
        minimum_reference_price=200.0,
        minimum_discount_percent=69,
    ) is False


def test_big_ticket_drop_below_69_percent_is_not_price_error() -> None:
    offer = HPPriceOffer(
        product_id=BIG_PRODUCT.catalog_entry_id,
        part_number=BIG_PRODUCT.sku,
        sku=BIG_PRODUCT.sku,
        current_price=310.01,
        msrp_price=1000.0,
        in_stock=True,
        can_add_to_cart=True,
    )
    assert is_big_ticket_price_error(
        BIG_PRODUCT,
        offer,
        minimum_reference_price=200.0,
        minimum_discount_percent=69,
    ) is False


def test_prior_exact_big_ticket_price_can_prove_error_without_msrp() -> None:
    product = CatalogProduct(
        **{
            **BIG_PRODUCT.__dict__,
            "previous_current_price": 800.0,
            "previous_reference_price": 800.0,
            "previous_in_stock": True,
        }
    )
    offer = HPPriceOffer(
        product_id=product.catalog_entry_id,
        part_number=product.sku,
        sku=product.sku,
        current_price=100.0,
        msrp_price=None,
        in_stock=True,
        can_add_to_cart=True,
    )
    assert is_big_ticket_price_error(
        product,
        offer,
        minimum_reference_price=200.0,
        minimum_discount_percent=69,
    ) is True


def test_service_plan_with_notebook_in_title_is_a_plan() -> None:
    product = CatalogProduct(
        product_key="hp-product:plan-notebook",
        product_url=(
            "https://www.hp.com/us-en/shop/pdp/"
            "hp-3y-premium-onsite-notebook-p-u85jle-1"
        ),
        sku="U85JLE",
        catalog_entry_id="2001",
        title="HP 3y Onsite Notebook",
        image_url="",
    )
    assert classify_hp_product(product.title, product.product_url) == "plan"
    assert is_service_plan_product(product) is True
    assert is_computer_product(product) is False


def test_pickup_and_return_plan_for_consumer_notebooks_is_a_plan() -> None:
    assert (
        classify_hp_product(
            "HP 2 Year Pickup and Return for Consumer Notebooks",
            "https://www.hp.com/us-en/shop/pdp/"
            "hp-2-year-pickup-and-return-for-consumer-notebooks-p-u9wz7e-1",
        )
        == "plan"
    )
    assert (
        classify_hp_product(
            "HP® 3 Yr Pickup & Return Warranty for Notebooks",
            "https://www.hp.com/us-en/shop/pdp/hp-3-yr-pickup-return-warranty",
        )
        == "plan"
    )


def test_care_pack_and_post_warranty_titles_are_plans() -> None:
    assert (
        classify_hp_product(
            "HP 3 year Care Pack w/Accidental Damage Protection for Notebooks",
            "https://www.hp.com/us-en/shop/pdp/hp-care-pack-notebook",
        )
        == "plan"
    )
    assert (
        classify_hp_product(
            "HP 1 Year Post Warranty Pickup and Return for HP Notebooks",
            "https://www.hp.com/us-en/shop/pdp/hp-1-year-post-warranty-notebook",
        )
        == "plan"
    )


def test_real_laptop_with_bundled_warranty_stays_a_computer() -> None:
    product = CatalogProduct(
        product_key="hp-product:zbook-warranty-bundle",
        product_url=(
            "https://www.hp.com/us-en/shop/pdp/"
            "hp-zbook-fury-g1i-16-inch-mobile-workstation-pc-wolf-pro-"
            "security-edition-p-c3fk4ua-aba-1"
        ),
        sku="C3FK4UA",
        catalog_entry_id="2002",
        title=(
            "HP ZBook Fury G1i 16 Mobile Workstation PC with 3 Yr Warranty "
            "& Wolf Pro Security"
        ),
        image_url="",
    )
    assert classify_hp_product(product.title, product.product_url) == "computer"
    assert is_computer_product(product) is True
    assert is_service_plan_product(product) is False


def test_real_omnibook_laptop_is_a_computer() -> None:
    assert (
        classify_hp_product(
            "HP OmniBook 5 Laptop Next Gen AI 16-bf000, 16\"",
            "https://www.hp.com/us-en/shop/pdp/hp-omnibook-5-laptop-16-bf000",
        )
        == "computer"
    )


def test_slug_identity_wins_over_mismatched_title() -> None:
    # Live-measured scrape drift: a service-plan title sitting on a real
    # laptop row, and a laptop title sitting on a service-plan row. The URL
    # slug is the product's own identity and decides.
    assert (
        classify_hp_product(
            "HP 5 year Next Business Day Onsite HW Support w/Defective "
            "Media Retention for LaserJet Pro M501",
            "https://www.hp.com/us-en/shop/pdp/hp-envy-laptop-16-h1047nr",
        )
        == "computer"
    )
    assert (
        classify_hp_product(
            "HP OmniBook X Flip 2-in-1 Laptop Next Gen AI 14, Windows 11 "
            "Home, AMD Ryzen AI 9, 32GB RAM, 2TB SSD",
            "https://www.hp.com/us-en/shop/pdp/"
            "hp-4-year-onsite-care-workstation-hardware-support-p-u61dte-1",
        )
        == "plan"
    )


def test_laptop_backpack_is_physical_not_a_computer() -> None:
    assert (
        classify_hp_product(
            "HP Travel 25 Liter 15.6 Iron Grey Laptop Backpack",
            "https://www.hp.com/us-en/shop/pdp/"
            "hp-travel-25-liter-156-iron-grey-laptop-backpack",
        )
        == "physical"
    )


def test_plan_at_95_percent_off_is_never_a_price_error() -> None:
    product = CatalogProduct(
        product_key="hp-product:plan-cheap",
        product_url=(
            "https://www.hp.com/us-en/shop/pdp/"
            "hp-3y-premium-onsite-notebook-p-u85jle-1"
        ),
        sku="U85JLE",
        catalog_entry_id="2003",
        title="HP 3y Onsite Notebook",
        image_url="",
        previous_current_price=1000.0,
        previous_reference_price=1000.0,
        previous_in_stock=True,
    )
    offer = HPPriceOffer(
        product_id=product.catalog_entry_id,
        part_number=product.sku,
        sku=product.sku,
        current_price=50.0,
        msrp_price=1000.0,
        in_stock=True,
        can_add_to_cart=True,
    )
    assert is_big_ticket_product(
        product,
        offer,
        minimum_reference_price=200.0,
    ) is False
    assert is_big_ticket_price_error(
        product,
        offer,
        minimum_reference_price=200.0,
        minimum_discount_percent=69,
    ) is False


async def _insert_product(conn, product, *, price_cents, checked_at, next_check_at) -> None:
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


def test_plan_product_is_never_claimed_even_when_due_and_expensive() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        now = datetime(2026, 8, 2, 20, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=1)).isoformat()

        plan = CatalogProduct(
            product_key="hp-product:plan-claim",
            product_url=(
                "https://www.hp.com/us-en/shop/pdp/"
                "hp-3y-premium-onsite-notebook-p-u85jle-1"
            ),
            sku="U85JLE",
            catalog_entry_id="3001",
            title="HP 3y Onsite Notebook",
            image_url="",
        )
        laptop = CatalogProduct(
            product_key="hp-product:laptop-claim",
            product_url=(
                "https://www.hp.com/us-en/shop/pdp/hp-omnibook-5-laptop-16"
            ),
            sku="LAP123",
            catalog_entry_id="3002",
            title="HP OmniBook 5 Laptop Next Gen AI 16",
            image_url="",
        )
        mouse = CatalogProduct(
            product_key="hp-product:mouse-claim",
            product_url="https://www.hp.com/us-en/shop/pdp/hp-wireless-mouse",
            sku="MOU123",
            catalog_entry_id="3003",
            title="HP Wireless Mouse",
            image_url="",
        )
        # The plan is the oldest-due and most expensive row: under the old
        # price-only claim it would take the first protected slot.
        await _insert_product(conn, plan, price_cents=100000, checked_at=old, next_check_at=old)
        await _insert_product(conn, laptop, price_cents=100000, checked_at=old, next_check_at=old)
        await _insert_product(conn, mouse, price_cents=5000, checked_at=old, next_check_at=old)
        await conn.commit()

        claimed = await claim_price_error_offer_batch(
            db,
            limit=80,
            minimum_reference_price=200.0,
            now=now,
        )
        claimed_keys = [product.product_key for product in claimed]
        assert plan.product_key not in claimed_keys
        # The computer takes the protected lane (claimed first); the physical
        # accessory still gets normal background polling.
        assert claimed_keys[0] == laptop.product_key
        assert mouse.product_key in claimed_keys
        await conn.close()

    asyncio.run(run())


def test_claim_survives_a_head_of_stale_plans_older_than_everything() -> None:
    """Regression: plans are never claimed, so their offer_checked_at never
    advances and they permanently age to the head of the oldest-first queue.
    The claim must scan past more stale plans than any fetch cap and still
    reach the computers behind them (live failure 2026-12-09: the watcher
    starved to offers=0/0 with 921 plans holding the oldest timestamps)."""

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        now = datetime(2026, 12, 9, 6, 40, tzinfo=timezone.utc)
        plan_time = (now - timedelta(hours=2)).isoformat()
        newer = (now - timedelta(hours=1)).isoformat()

        # 700 stale plans: more than the old protected fetch cap (480) and
        # more than the old background fetch cap (640), all oldest-first.
        for index in range(700):
            plan = CatalogProduct(
                product_key=f"hp-product:stale-plan-{index}",
                product_url=(
                    "https://www.hp.com/us-en/shop/pdp/"
                    f"hp-3y-premium-onsite-notebook-p-u{index:05d}e-1"
                ),
                sku=f"PL{index:05d}",
                catalog_entry_id=str(10000 + index),
                title="HP 3y Onsite Notebook",
                image_url="",
            )
            await _insert_product(
                conn, plan, price_cents=100000,
                checked_at=plan_time, next_check_at=plan_time,
            )

        computers = []
        for index in range(5):
            laptop = CatalogProduct(
                product_key=f"hp-product:queued-laptop-{index}",
                product_url=(
                    "https://www.hp.com/us-en/shop/pdp/"
                    f"hp-omnibook-5-laptop-16-{index}"
                ),
                sku=f"LQ{index:05d}",
                catalog_entry_id=str(20000 + index),
                title="HP OmniBook 5 Laptop Next Gen AI 16",
                image_url="",
            )
            computers.append(laptop)
            await _insert_product(
                conn, laptop, price_cents=100000,
                checked_at=newer, next_check_at=newer,
            )
        mouse = CatalogProduct(
            product_key="hp-product:queued-mouse",
            product_url="https://www.hp.com/us-en/shop/pdp/hp-wireless-mouse",
            sku="MOU999",
            catalog_entry_id="30000",
            title="HP Wireless Mouse",
            image_url="",
        )
        await _insert_product(
            conn, mouse, price_cents=5000,
            checked_at=newer, next_check_at=newer,
        )
        await conn.commit()

        claimed = await claim_price_error_offer_batch(
            db,
            limit=80,
            minimum_reference_price=200.0,
            now=now,
        )
        claimed_keys = [product.product_key for product in claimed]
        # Every computer behind the plan wall is claimed, protected lane first.
        assert claimed_keys[: len(computers)] == [
            product.product_key for product in computers
        ]
        # Background slots still fill with the physical product.
        assert mouse.product_key in claimed_keys
        # No plan is ever claimed.
        assert not any("stale-plan" in key for key in claimed_keys)
        await conn.close()

    asyncio.run(run())


def test_known_big_ticket_product_gets_protected_claim_priority() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        now = datetime(2026, 8, 2, 20, 0, tzinfo=timezone.utc)
        old = (now - timedelta(hours=1)).isoformat()

        await conn.execute(
            f"""
            INSERT INTO {PRODUCT_TABLE} (
                product_key, product_url, sku, catalog_entry_id, title, image_url,
                first_seen_at, last_seen_at, page_next_check_at, offer_checked_at,
                offer_next_check_at, current_price_cents, reference_price_cents
            ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                BIG_PRODUCT.product_key,
                BIG_PRODUCT.product_url,
                BIG_PRODUCT.sku,
                BIG_PRODUCT.catalog_entry_id,
                BIG_PRODUCT.title,
                old,
                old,
                old,
                old,
                old,
                100000,
                100000,
            ),
        )
        await conn.execute(
            f"""
            INSERT INTO {PRODUCT_TABLE} (
                product_key, product_url, sku, catalog_entry_id, title, image_url,
                first_seen_at, last_seen_at, page_next_check_at, offer_checked_at,
                offer_next_check_at, current_price_cents, reference_price_cents
            ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                CHEAP_PRODUCT.product_key,
                CHEAP_PRODUCT.product_url,
                CHEAP_PRODUCT.sku,
                CHEAP_PRODUCT.catalog_entry_id,
                CHEAP_PRODUCT.title,
                old,
                old,
                old,
                old,
                old,
                5499,
                5499,
            ),
        )
        await conn.commit()

        claimed = await claim_price_error_offer_batch(
            db,
            limit=1,
            minimum_reference_price=200.0,
            now=now,
        )
        assert [product.product_key for product in claimed] == [BIG_PRODUCT.product_key]

        await reschedule_products(
            db,
            product_keys=[BIG_PRODUCT.product_key],
            delay=timedelta(seconds=45),
            now=now,
        )
        cursor = await conn.execute(
            f"SELECT offer_next_check_at FROM {PRODUCT_TABLE} WHERE product_key = ?",
            (BIG_PRODUCT.product_key,),
        )
        assert (await cursor.fetchone())[0] == (now + timedelta(seconds=45)).isoformat()
        await conn.close()

    asyncio.run(run())
