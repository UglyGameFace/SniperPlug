"""Marketplace-comp trigger: a cheap third-party offer buys an exact look.

Before this change, exact-detail scheduling keyed entirely off the
selected (buy-box) offer's apparent discount. An item at a normal
selected price whose *marketplace comp* (bestMarketplacePrice — the
cheapest third-party offer on the same item) sat at a price-error
ratio was scheduled like any other normal item, so the sibling-offer
walk never read its offers and the cheap third-party offer stayed
invisible.

The trigger (sniperplug.services.walmart_comp_trigger) fires when the
comp is <= 20% of a list reference >= $50 while the selected offer is
not itself extreme. It only reschedules: +priority in the shared
enrichment priority (queue rows and foreground selection alike) and a
cooldown-bounded rearm of an already-verified queue row. It creates
no lead, card, or post; the exact look it buys runs the unchanged
fail-closed gates, and the sibling walk decides what the item's
offers are worth.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiosqlite

from sniperplug.models.candidate import SourceCandidate
from sniperplug.providers.walmart import WalmartAffiliateConfig, WalmartProvider
from sniperplug.services.walmart_comp_trigger import marketplace_comp_trigger
from sniperplug.services.walmart_exact_price_enrichment import (
    _enrichment_priority,
    enrich_walmart_exact_prices,
    is_sibling_offer_candidate,
)
from sniperplug.services.walmart_exact_verification_queue import (
    QUEUE_TABLE,
    ensure_walmart_exact_verification_queue,
)
from sniperplug.services.walmart_exact_verification_queue_bulk import (
    enqueue_walmart_exact_verification_candidates_bulk,
)


ITEM_ID = "424242"


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


def _discovery_candidate(**overrides) -> SourceCandidate:
    """An HP laptop at a normal selected price with a $9.99 comp."""

    base = dict(
        source_key="walmart",
        retailer="Walmart",
        title="HP Pavilion 15.6 inch Laptop, Intel Core i7, 16GB RAM, 512GB SSD",
        product_url=f"https://www.walmart.com/ip/{ITEM_ID}",
        direct_product_url=f"https://www.walmart.com/ip/{ITEM_ID}",
        current_price=499.99,
        api_current_price=499.99,
        product_id=ITEM_ID,
        product_id_type="sku",
        sku=ITEM_ID,
        selected_offer_id=ITEM_ID,
        seller_name="Walmart.com",
        variant_attributes={
            "finderSourceQuery": "laptop clearance",
            "referenceContextPrice": "899.99",
            "referenceContextSource": "msrp",
            "marketplaceCompPrice": "9.99",
            "marketplaceCompSource": "bestMarketplacePrice.price",
            "marketplaceCompSeller": "DealHunterz",
        },
    )
    base.update(overrides)
    return SourceCandidate(**base)


def _without_comp(candidate: SourceCandidate) -> SourceCandidate:
    attrs = dict(candidate.variant_attributes or {})
    attrs.pop("marketplaceCompPrice", None)
    candidate.variant_attributes = attrs
    return candidate


# ------------------------------------------------------------------ detector


def test_cheap_comp_triggers() -> None:
    trigger = marketplace_comp_trigger(_discovery_candidate())
    assert trigger is not None
    assert trigger.comp_price == 9.99
    assert trigger.listed_reference == 899.99


def test_normal_comp_does_not_trigger() -> None:
    candidate = _discovery_candidate()
    candidate.variant_attributes["marketplaceCompPrice"] = "450.00"
    assert marketplace_comp_trigger(candidate) is None


def test_comp_needs_a_real_list_reference() -> None:
    candidate = _discovery_candidate()
    # $99.99 is Walmart's placeholder list: no real reference exists.
    candidate.variant_attributes["referenceContextPrice"] = "99.99"
    assert marketplace_comp_trigger(candidate) is None
    # A list under the $50 floor cannot carry the ratio either.
    candidate.variant_attributes["referenceContextPrice"] = "40.00"
    assert marketplace_comp_trigger(candidate) is None


def test_no_comp_no_trigger() -> None:
    assert marketplace_comp_trigger(_without_comp(_discovery_candidate())) is None


def test_selected_offer_already_extreme_is_not_double_triggered() -> None:
    # Selected offer itself at $9.99 against the $899.99 list: the
    # existing extreme-discovery path owns this item.
    candidate = _discovery_candidate(current_price=9.99, api_current_price=9.99)
    assert marketplace_comp_trigger(candidate) is None


# ------------------------------------------------------------------ priority


def test_comp_trigger_boosts_scheduling_priority() -> None:
    with_comp = _enrichment_priority(_discovery_candidate(), min_discount=40)
    without_comp = _enrichment_priority(
        _without_comp(_discovery_candidate()), min_discount=40
    )
    assert with_comp - without_comp >= 400.0


# ------------------------------------------------------------------- enqueue


async def _enqueue(db, candidates):
    return await enqueue_walmart_exact_verification_candidates_bulk(
        db, candidates, min_discount=40, source_label="scheduled:test"
    )


def test_comp_candidate_enqueues_with_boosted_priority() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        db = FakeDatabase(conn)
        try:
            await ensure_walmart_exact_verification_queue(db)
            plain = _without_comp(_discovery_candidate())
            comped = _discovery_candidate()
            comped.product_id = comped.sku = "515151"
            comped.product_url = comped.direct_product_url = (
                "https://www.walmart.com/ip/515151"
            )
            await _enqueue(db, [plain, comped])
            rows = {}
            cursor = await conn.execute(
                f"SELECT item_id, priority_score, status FROM {QUEUE_TABLE}"
            )
            for item_id, priority, status in await cursor.fetchall():
                rows[item_id] = (priority, status)
            assert rows[ITEM_ID][1] == "pending"
            assert rows["515151"][1] == "pending"
            # Same item shape; only the comp differs.
            assert rows["515151"][0] - rows[ITEM_ID][0] >= 40000
        finally:
            await conn.close()

    asyncio.run(run())


def test_duplicate_comp_sightings_dedupe_to_one_row() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        db = FakeDatabase(conn)
        try:
            await ensure_walmart_exact_verification_queue(db)
            candidate = _discovery_candidate()
            await _enqueue(db, [candidate])
            await _enqueue(db, [candidate])
            cursor = await conn.execute(
                f"SELECT COUNT(*) FROM {QUEUE_TABLE} WHERE item_id = ?",
                (ITEM_ID,),
            )
            assert (await cursor.fetchone())[0] == 1
        finally:
            await conn.close()

    asyncio.run(run())


async def _seed_verified_row(conn, candidate, *, verified_hours_ago: float) -> None:
    """Seed a verified row the enqueue upsert cannot wake on its own:
    same apparent prices and the same discovery snapshot the incoming
    candidate produces, so only the comp rearm can move it."""

    from sniperplug.services.walmart_fresh_discovery_proof import (
        build_fresh_discovery_offer_snapshot,
    )

    now = datetime.now(timezone.utc)
    verified_at = (now - timedelta(hours=verified_hours_ago)).isoformat()
    next_attempt = (now + timedelta(hours=6)).isoformat()
    snapshot = build_fresh_discovery_offer_snapshot(candidate)
    await conn.execute(
        f"INSERT INTO {QUEUE_TABLE} ("
        "item_id, priority_score, apparent_current_cents, "
        "apparent_reference_cents, apparent_discount_bps, title, "
        "product_url, image_url, route_hint, source_label, "
        "discovered_count, first_seen_at, last_seen_at, status, "
        "attempt_count, next_attempt_at, verified_at, exact_current_cents, "
        "discovery_snapshot_json, discovery_snapshot_at"
        ") VALUES (?, 100, 49999, 89999, 4446, 'HP Pavilion', "
        "'https://www.walmart.com/ip/424242', '', '', 'scheduled:test', "
        "1, ?, ?, 'verified_no_reference', 1, ?, ?, 49999, ?, ?)",
        (
            ITEM_ID,
            verified_at,
            verified_at,
            next_attempt,
            verified_at,
            snapshot,
            verified_at,
        ),
    )
    await conn.commit()


def test_comp_trigger_rearms_stale_verified_row() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        db = FakeDatabase(conn)
        try:
            await ensure_walmart_exact_verification_queue(db)
            candidate = _discovery_candidate()
            await _seed_verified_row(conn, candidate, verified_hours_ago=7)
            result = await _enqueue(db, [candidate])
            assert result.comp_trigger_rearmed == 1
            cursor = await conn.execute(
                f"SELECT status, next_attempt_at FROM {QUEUE_TABLE} "
                "WHERE item_id = ?",
                (ITEM_ID,),
            )
            status, next_attempt_at = await cursor.fetchone()
            assert status == "pending"
            assert next_attempt_at <= datetime.now(timezone.utc).isoformat()
        finally:
            await conn.close()

    asyncio.run(run())


def test_comp_trigger_respects_rearm_cooldown() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        db = FakeDatabase(conn)
        try:
            await ensure_walmart_exact_verification_queue(db)
            candidate = _discovery_candidate()
            await _seed_verified_row(conn, candidate, verified_hours_ago=1)
            result = await _enqueue(db, [candidate])
            assert result.comp_trigger_rearmed == 0
            cursor = await conn.execute(
                f"SELECT status FROM {QUEUE_TABLE} WHERE item_id = ?",
                (ITEM_ID,),
            )
            assert (await cursor.fetchone())[0] == "verified_no_reference"
        finally:
            await conn.close()

    asyncio.run(run())


def test_normal_comp_does_not_rearm_verified_row() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        db = FakeDatabase(conn)
        try:
            await ensure_walmart_exact_verification_queue(db)
            candidate = _discovery_candidate()
            await _seed_verified_row(conn, candidate, verified_hours_ago=7)
            candidate.variant_attributes["marketplaceCompPrice"] = "450.00"
            result = await _enqueue(db, [candidate])
            assert result.comp_trigger_rearmed == 0
        finally:
            await conn.close()

    asyncio.run(run())


# ------------------------------------------------- integration: sibling walk


class FakeDetailProvider:
    def __init__(self, payloads: dict[str, dict]):
        self.payloads = payloads
        self.inner = WalmartProvider(
            WalmartAffiliateConfig(
                enabled=True, consumer_id="test", private_key_b64="unused"
            )
        )

    async def fetch_product_detail_payload(self, item_id: str) -> dict:
        return self.payloads[item_id]


def _laptop_payload() -> dict:
    return {
        "itemId": 424242,
        "name": "HP Pavilion 15.6 inch Laptop, Intel Core i7, 16GB RAM, 512GB SSD",
        "salePrice": 499.99,
        "msrp": 899.99,
        "listPrice": 899.99,
        "sellerName": "Walmart",
        "availableOnline": True,
        "stock": "Available",
        "categoryPath": (
            "Home Page/Electronics/Computers, Laptops and Tablets/"
            "Laptops/HP Laptops"
        ),
        "selectedOffer": {
            "offerId": "main-offer-1",
            "currentPrice": 499.99,
            "sellerName": "Walmart.com",
        },
        "offers": [
            {
                "offerId": "main-offer-1",
                "currentPrice": 499.99,
                "sellerName": "Walmart.com",
            },
            {
                "offerId": "sibling-deal-1",
                "currentPrice": 9.99,
                "sellerName": "DealHunterz",
                "sellerId": "seller-123",
                "freeShipping": True,
                "marketplace": True,
            },
        ],
    }


def test_comp_triggered_item_flows_into_sibling_walk() -> None:
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        db = FakeDatabase(conn)
        try:
            await ensure_walmart_exact_verification_queue(db)
            candidate = _discovery_candidate()
            # The comp buys the item its exact look: it is enqueued,
            # pending, at boosted priority.
            assert marketplace_comp_trigger(candidate) is not None
            await _enqueue(db, [candidate])
            cursor = await conn.execute(
                f"SELECT status FROM {QUEUE_TABLE} WHERE item_id = ?",
                (ITEM_ID,),
            )
            assert (await cursor.fetchone())[0] == "pending"
        finally:
            await conn.close()

        # The exact look itself: the detail payload is fetched and the
        # sibling walk reads every offer on the item, surfacing the
        # $9.99 third-party offer the comp pointed at.
        provider = FakeDetailProvider({ITEM_ID: _laptop_payload()})
        result = await enrich_walmart_exact_prices(
            [_discovery_candidate()], provider=provider, limit=1
        )
        siblings = {c.selected_offer_id: c for c in result.sibling_candidates}
        assert set(siblings) == {"sibling-deal-1"}
        sibling = siblings["sibling-deal-1"]
        assert is_sibling_offer_candidate(sibling)
        assert sibling.seller_name == "DealHunterz"
        assert sibling.current_price == 9.99

    asyncio.run(run())
