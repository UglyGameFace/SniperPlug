"""Public extreme lane: everyday-price gate, honest evidence, honest look.

Regression home for the 2026-12-11 owner screenshot: an Enfamil A.R.
baby formula tub (SKU 15747425) at its everyday $45.97 posted publicly in
#walmart-deals as an "Extreme exact-price find" with the hardcoded
reasons "high-value product type / official Walmart exact-item price",
on a teal scout card one shade away from the verified-markdown green.

Three fixes are proven here:
* consumables never qualify for the public extreme lane on exact price
  or listed-price anomaly alone, and a lead whose anomaly evidence is a
  reference the payload itself flags untrusted does not post;
* the public fanout applies the same stable-price history gate as the
  underprice DM lane — an offer at its established everyday price does
  not post, while a genuine drop below the stable price still does;
* every unverified lead card is orange and leads its title with the
  unverified status, stating the actual evidence that qualified it —
  no hardcoded reasons, no hardcoded score, no "find" wording.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import aiosqlite
import discord
import pytest

from sniperplug.models.candidate import SourceCandidate
from sniperplug.services import walmart_extreme_price_fanout as extreme
from sniperplug.services.autoscan_live_guild_reconciliation import (
    LiveAutoScanGuild,
    LiveGuildLoadResult,
)
from sniperplug.services.walmart_exact_verification_queue import (
    QUEUE_TABLE,
    _candidate_snapshot,
    ensure_walmart_exact_verification_queue,
)
from sniperplug.services.walmart_global_offer_memory import (
    GLOBAL_OFFER_MEMORY_TABLE,
    ensure_global_offer_memory_table,
    exact_offer_identity,
)


@pytest.fixture(autouse=True)
def _fanout_unit_price_recheck(monkeypatch):
    async def _verified(_candidate, *, page_price=False):
        return None

    monkeypatch.setattr(extreme, "live_extreme_offer_rejection_reason", _verified)


def _candidate(*, title, price, item_id="29500011", offer_id="offer-1", **attrs):
    base_attrs = {
        "sellerId": "walmart",
        "seller": "Walmart",
        "walmartSeller": "yes",
        "exactDetailItemId": item_id,
        "exactDetailPriceProof": "yes",
        "availableOnline": "yes",
    }
    base_attrs.update(attrs)
    return SourceCandidate(
        source_key="walmart_exact_detail_queue",
        retailer="Walmart",
        title=title,
        product_url=f"https://www.walmart.com/ip/{item_id}",
        direct_product_url=f"https://www.walmart.com/ip/{item_id}",
        current_price=price,
        api_current_price=price,
        product_id=item_id,
        product_id_type="sku",
        sku=item_id,
        selected_offer_id=offer_id,
        seller_name="Walmart",
        fulfillment_type="shipping",
        stock_status="In stock",
        can_add_to_cart=True,
        variant_attributes=base_attrs,
    )


def _enfamil(**overrides):
    kwargs = dict(
        title=(
            "Enfamil A.R. Powder Baby Formula, Designed to Reduce Frequent "
            "Spit-Up in 1 Week, 19.5 Oz Tub"
        ),
        price=45.97,
        item_id="15747425",
        offer_id="BDEAE664E4554A789B8A652DDF657EA0",
        msrp="249.99",
        categoryPath="Baby/Baby Formula/Enfamil",
        productType="Baby Formula",
    )
    kwargs.update(overrides)
    return _candidate(**kwargs)


# ------------------------------------------------------------- consumables


def test_enfamil_everyday_price_never_posts_publicly() -> None:
    """The named regression: the screenshot shape is rejected outright."""
    candidate = _enfamil()
    assert extreme.extreme_rejection_reason(candidate) == "consumable_not_public_extreme"
    assert extreme.build_extreme_price_card(candidate) is None
    assert not extreme.eligible_exact_extreme_candidate(candidate)


def test_enfamil_rejected_without_a_list_price_too() -> None:
    candidate = _enfamil(msrp=None)
    candidate.variant_attributes.pop("msrp")
    assert extreme.extreme_rejection_reason(candidate) == "consumable_not_public_extreme"


def test_consumable_class_blocked_on_title_or_category() -> None:
    by_title = _candidate(
        title="Infant Formula Powder 12.4 Oz Can", price=8.0,
    )
    assert extreme.extreme_rejection_reason(by_title) == "consumable_not_public_extreme"
    by_category = _candidate(
        title="Gentle Powder 19.5 Oz Tub", price=45.97, msrp="249.99",
        categoryPath="Baby/Baby Formula/Store Brand",
    )
    assert extreme.extreme_rejection_reason(by_category) == "consumable_not_public_extreme"


# ------------------------------------------------------- untrusted reference


def test_untrusted_context_reference_never_qualifies_on_its_own() -> None:
    # The #399 exhibit shape in this lane: a non-hardware good at $10.49
    # against a $74 list whose reference is context-only. The guarded
    # soft-goods branch requires a >=$100 list and >=$75 savings from
    # Walmart itself, so this shape is rejected outright.
    garden = _candidate(
        title="Raised Garden Bed Planter Box", price=10.49,
        msrp="74.00", referencePriceTrusted="no",
        categoryPath="Patio & Garden/Gardening/Planters",
    )
    assert extreme.extreme_rejection_reason(garden) is not None
    assert extreme.build_extreme_price_card(garden) is None
    # And a trusted-reference oddball loses its only evidence when the
    # payload flags the reference untrusted (the flag-gated path).
    oddball = _candidate(
        title="Niche Collector Set", price=10.0,
        referencePriceTrusted="no",
    )
    oddball.typical_price = 80.0
    oddball.api_reference_price = 80.0
    assert extreme.extreme_rejection_reason(oddball) is not None


# ------------------------------------------------------------------- visual


def test_unverified_card_look_is_unmistakable() -> None:
    phone = _candidate(title="Samsung Galaxy Tab S9 128GB", price=1.0)
    card = extreme.build_extreme_price_card(phone)
    assert card is not None
    assert card.embed.color == discord.Color.orange()
    assert card.embed.color != discord.Color.teal()
    assert card.embed.color != discord.Color.green()
    assert card.embed.title.startswith("⚠️ UNVERIFIED LEAD — not a verified deal:")
    assert "find" not in card.embed.title.lower().split(":", 1)[0]
    text = str(card.embed.to_dict())
    assert "not a verified markdown" in text.lower()
    assert "high-value product type" not in text
    # Actual evidence for the <=$10 path: the exact price and the ceiling.
    assert "$1.00" in text
    assert "no reference price is claimed" in text


def test_page_price_card_uses_the_same_unverified_look() -> None:
    item_id = "425031866"
    page = SourceCandidate(
        source_key="walmart_exact_detail_queue",
        retailer="Walmart",
        title="Apple iPhone 11 - AT&T - 64GB Green",
        product_url=f"https://www.walmart.com/ip/{item_id}",
        direct_product_url=f"https://www.walmart.com/ip/{item_id}",
        current_price=None,
        api_current_price=None,
        product_id=item_id,
        product_id_type="sku",
        sku=item_id,
        selected_offer_id="OFFER123",
        seller_name="Walmart",
        fulfillment_type="shipping",
        stock_status="In stock",
        can_add_to_cart=True,
        variant_attributes={
            "sellerId": "F55CDC31AB754BB68FE0B39041159D63",
            "seller": "Walmart",
            "walmartSeller": "yes",
            "exactDetailItemId": item_id,
            "exactDetailPriceProof": "yes",
            "exactDetailOfferId": "OFFER123",
            "pageIdentityRecoveryStatus": "verified_identity",
            "pageIdentityRecoveryPrice": "1.00",
            "pageIdentityRecoverySource": "script[0]",
        },
    )
    card = extreme.build_page_price_extreme_card(page)
    assert card is not None
    assert card.embed.color == discord.Color.orange()
    assert card.embed.title.startswith("⚠️ UNVERIFIED LEAD — not a verified deal:")
    assert "high-value product type" not in str(card.embed.to_dict())


# ------------------------------------------------------------- history gate


async def _seed_stable_memory(conn, candidate, *, stable_price_cents) -> None:
    identity = exact_offer_identity(candidate)
    assert identity is not None
    first = "2026-12-01T00:00:00+00:00"
    last = "2026-12-03T00:00:00+00:00"
    await conn.execute(
        f"INSERT INTO {GLOBAL_OFFER_MEMORY_TABLE} ("
        "identity_key, identity_version, item_id, offer_id, seller_key, "
        "variant_key, condition_key, fulfillment_key, current_price_cents, "
        "candidate_price_cents, candidate_seen_count, candidate_first_seen_at, "
        "candidate_last_seen_at, stable_price_cents, stable_seen_count, "
        "stable_first_seen_at, stable_last_confirmed_at, lowest_seen_cents, "
        "first_seen_at, last_seen_at, last_status"
        ") VALUES (?, 'v1', ?, ?, ?, ?, ?, ?, ?, ?, 3, ?, ?, ?, 3, ?, ?, ?, ?, ?, 'same_or_higher')",
        (
            identity.identity_key,
            identity.item_id,
            identity.offer_id,
            identity.seller_key,
            identity.variant_key,
            identity.condition_key,
            identity.fulfillment_key,
            stable_price_cents,
            stable_price_cents,
            first,
            last,
            stable_price_cents,
            first,
            last,
            stable_price_cents,
            first,
            last,
        ),
    )
    await conn.commit()


async def _run_fanout(monkeypatch, candidate, *, stable_price_cents=None):
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    db = SimpleNamespace(require_conn=lambda: conn)
    posts = []
    try:
        await ensure_walmart_exact_verification_queue(db)
        await ensure_global_offer_memory_table(db)
        await extreme.ensure_extreme_tables(db)
        await extreme.set_extreme_alerts_enabled(db, 295, True)
        if stable_price_cents is not None:
            await _seed_stable_memory(
                conn, candidate, stable_price_cents=stable_price_cents
            )
        now = datetime.now(timezone.utc).isoformat()
        await conn.execute(
            f"INSERT INTO {QUEUE_TABLE} "
            "(item_id, first_seen_at, last_seen_at, next_attempt_at, "
            "status, verified_at, exact_current_cents, snapshot_json) "
            "VALUES (?, ?, ?, ?, 'verified_no_reference', ?, ?, ?)",
            (
                candidate.product_id,
                now,
                now,
                now,
                now,
                int(round(float(candidate.api_current_price) * 100)),
                _candidate_snapshot(candidate),
            ),
        )
        await conn.commit()

        async def fake_live(db_arg, bot_arg, *, required_retailer):
            return LiveGuildLoadResult(guilds=(LiveAutoScanGuild(295, 123),))

        async def fake_post(**kwargs):
            posts.append(kwargs)
            return SimpleNamespace(posted=1, errors=())

        monkeypatch.setattr(extreme, "list_live_public_alert_guilds", fake_live)
        monkeypatch.setattr(extreme, "maybe_post_public_deal_cards", fake_post)
        result = await extreme.fanout_recent_extreme_walmart_prices(
            SimpleNamespace(db=db)
        )
        return result, posts
    finally:
        await conn.close()


def test_public_fanout_history_gate_blocks_everyday_price(monkeypatch) -> None:
    phone = _candidate(title="Samsung Galaxy Tab S9 128GB", price=1.0)
    result, posts = asyncio.run(
        _run_fanout(monkeypatch, phone, stable_price_cents=100)
    )
    assert result["posted"] == 0
    assert posts == []


def test_public_fanout_genuine_drop_below_stable_price_still_posts(monkeypatch) -> None:
    phone = _candidate(title="Samsung Galaxy Tab S9 128GB", price=1.0)
    result, posts = asyncio.run(
        _run_fanout(monkeypatch, phone, stable_price_cents=500)
    )
    assert result["posted"] == 1
    assert len(posts) == 1


def test_public_fanout_first_sighting_still_posts(monkeypatch) -> None:
    phone = _candidate(title="Samsung Galaxy Tab S9 128GB", price=1.0)
    result, posts = asyncio.run(_run_fanout(monkeypatch, phone))
    assert result["posted"] == 1
    assert len(posts) == 1
