"""Sibling offers: every offer on an exact-checked Walmart item is read.

The exact-detail check priced only the selected (buy-box) offer. The same
detail payload also lists the item's other offers — other sellers,
including third-party marketplace sellers, and other conditions such as
Like New. A cheap sibling offer behind a normal selected price (an HP
laptop at $499.99 from Walmart with a $9.99 third-party offer on the same
item) was invisible to every lane.

The walk in ``walmart_exact_price_enrichment`` now builds one candidate
per sibling offer through the same builder + payload-identity + merge
path as the selected offer, scoped to that offer's own node. Isolation
runs both ways: a sibling never donates identity to the selected offer,
and the selected offer never donates price, seller, or shipping to a
sibling. Kept siblings are exact-verified for their own offer and are
routed only into the opt-in extreme lead flow (same card builders, same
unverified-price wording, same pre-send live recheck re-resolved to the
sibling offer, DM delivery to opted-in subscribers) — never a public
post, never a verified markdown or percentage claim, and never the
item-keyed verification queue. All existing verify/post cutoffs are
unchanged; the lead flow's own gates decide what is cheap enough.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from sniperplug.models.candidate import SourceCandidate
from sniperplug.providers.registry import provider_registry
from sniperplug.providers.walmart import WalmartAffiliateConfig, WalmartProvider
from sniperplug.services import walmart_extreme_price_fanout as extreme
from sniperplug.services.dm_deal_alerts import (
    DmDealAlertPreference,
    save_dm_deal_alert_preference,
)
from sniperplug.services.underprice_lead import build_underprice_lead_card
from sniperplug.services.walmart_exact_price_enrichment import (
    enrich_walmart_exact_prices,
    is_sibling_offer_candidate,
)


ITEM_ID = "424242"


class FakeDetailProvider:
    def __init__(self, payloads: dict[str, dict]):
        self.payloads = payloads
        self.calls: list[str] = []
        self.inner = WalmartProvider(
            WalmartAffiliateConfig(
                enabled=True,
                consumer_id="test",
                private_key_b64="unused",
            )
        )

    async def fetch_product_detail_payload(self, item_id: str) -> dict:
        self.calls.append(item_id)
        return self.payloads[item_id]


def _seed_candidate() -> SourceCandidate:
    return SourceCandidate(
        source_key="walmart",
        retailer="Walmart",
        title="HP Pavilion 15.6 inch Laptop, Intel Core i7, 16GB RAM, 512GB SSD",
        product_url=f"https://www.walmart.com/ip/{ITEM_ID}",
        current_price=499.99,
        api_current_price=499.99,
        product_id=ITEM_ID,
        product_id_type="sku",
        sku=ITEM_ID,
        selected_offer_id=ITEM_ID,
        variant_attributes={"finderSourceQuery": "laptop clearance"},
        signals=["clearance"],
    )


def _laptop_payload(offers: list[dict] | None = None) -> dict:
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
        "offers": offers
        if offers is not None
        else [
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


def _enrich(payload: dict):
    provider = FakeDetailProvider({ITEM_ID: payload})
    result = asyncio.run(
        enrich_walmart_exact_prices([_seed_candidate()], provider=provider, limit=1)
    )
    return result


def _siblings_by_offer_id(result) -> dict[str, SourceCandidate]:
    return {c.selected_offer_id: c for c in result.sibling_candidates}


# --------------------------------------------------------------------- walk


def test_cheap_third_party_sibling_surfaces_as_extreme_lead() -> None:
    result = _enrich(_laptop_payload())

    siblings = _siblings_by_offer_id(result)
    assert set(siblings) == {"sibling-deal-1"}
    sibling = siblings["sibling-deal-1"]
    assert is_sibling_offer_candidate(sibling)
    assert sibling.seller_name == "DealHunterz"
    assert sibling.current_price == 9.99
    assert sibling.api_current_price == 9.99
    assert sibling.variant_attributes["siblingOfferOfItemId"] == ITEM_ID

    card = extreme.build_extreme_price_card(sibling)
    assert card is not None
    text = " ".join(
        [str(card.embed.title), str(card.embed.footer.text or "")]
        + [f"{f.name} {f.value}" for f in card.embed.fields]
    )
    assert "NOT a verified markdown" in text
    assert "$9.99" in text
    assert "DealHunterz" in text
    # No discount percentage is ever derived from an unverified price.
    assert "% OFF" not in text.upper().replace("NOT A VERIFIED", "")


def test_main_offer_is_unchanged_and_siblings_stay_out_of_item_lanes() -> None:
    result = _enrich(_laptop_payload())

    assert len(result.candidates) == 1
    main = result.candidates[0]
    assert main.selected_offer_id == "main-offer-1"
    assert main.seller_name == "Walmart.com"
    assert main.current_price == 499.99
    assert not is_sibling_offer_candidate(main)
    # The sibling is not smuggled into the item's own candidate list, so it
    # can never reach the item-keyed verification queue or markdown lanes.
    assert all(
        c.selected_offer_id != "sibling-deal-1" for c in result.candidates
    )


def test_like_new_sibling_surfaces_with_its_condition() -> None:
    payload = _laptop_payload(
        offers=[
            {
                "offerId": "sibling-likenew-1",
                "currentPrice": 8.49,
                "sellerName": "ReNew Deals",
                "sellerId": "seller-9",
                "freeShipping": True,
                "marketplace": True,
                "condition": "Like New",
            }
        ]
    )
    result = _enrich(payload)

    siblings = _siblings_by_offer_id(result)
    assert set(siblings) == {"sibling-likenew-1"}
    sibling = siblings["sibling-likenew-1"]
    assert sibling.condition == "Like New"
    assert sibling.variant_attributes["selectedOfferCondition"] == "Like New"
    assert extreme.build_extreme_price_card(sibling) is not None


def test_normal_priced_sibling_is_read_but_is_not_a_lead() -> None:
    payload = _laptop_payload(
        offers=[
            {
                "offerId": "sibling-normal-1",
                "currentPrice": 479.99,
                "sellerName": "RegularSeller",
                "sellerId": "seller-44",
                "freeShipping": True,
                "marketplace": True,
            }
        ]
    )
    result = _enrich(payload)

    # The offer was read and exact-verified for its own identity...
    siblings = _siblings_by_offer_id(result)
    assert set(siblings) == {"sibling-normal-1"}
    sibling = siblings["sibling-normal-1"]
    assert sibling.current_price == 479.99
    # ...but the lead flow's unchanged gates reject it: $479.99 against an
    # $899.99 list is a normal price, not an extreme lead.
    assert extreme.build_extreme_price_card(sibling) is None
    assert build_underprice_lead_card(sibling) is None


def test_sibling_with_unknown_shipping_is_not_kept() -> None:
    # A third-party price without shipping truth has no payable price:
    # claiming one would invent a delivered price the API never returned.
    payload = _laptop_payload(
        offers=[
            {
                "offerId": "sibling-noship-1",
                "currentPrice": 5.00,
                "sellerName": "MysterySeller",
                "sellerId": "seller-77",
                "marketplace": True,
            }
        ]
    )
    result = _enrich(payload)
    assert result.sibling_candidates == ()


def test_sibling_without_seller_identity_is_not_kept() -> None:
    payload = _laptop_payload(
        offers=[
            {
                "offerId": "sibling-noseller-1",
                "currentPrice": 4.00,
                "freeShipping": True,
            }
        ]
    )
    result = _enrich(payload)
    assert result.sibling_candidates == ()


def test_selected_offer_listed_in_offers_is_not_duplicated() -> None:
    payload = _laptop_payload(
        offers=[
            {
                "offerId": "main-offer-1",
                "currentPrice": 499.99,
                "sellerName": "Walmart.com",
            }
        ]
    )
    result = _enrich(payload)
    assert result.sibling_candidates == ()


def test_no_offers_on_item_means_no_siblings() -> None:
    payload = _laptop_payload()
    del payload["offers"]
    result = _enrich(payload)
    assert result.sibling_candidates == ()


def test_siblings_are_read_from_offers_map_too() -> None:
    payload = _laptop_payload()
    payload["offersMap"] = {
        "sibling-deal-1": payload["offers"][1],
    }
    del payload["offers"]
    result = _enrich(payload)
    assert set(_siblings_by_offer_id(result)) == {"sibling-deal-1"}


def test_sibling_never_donates_seller_to_the_selected_offer() -> None:
    # The guard-test shape, driven through enrichment: the selected offer
    # has no seller of its own, and a Walmart.com sibling sits next to it.
    # The selected offer must stay seller-less (its identity stays blocked)
    # while the sibling is kept under its own seller identity.
    payload = {
        "itemId": 424242,
        "name": "HP Pavilion 15.6 inch Laptop, Intel Core i7, 16GB RAM, 512GB SSD",
        "availableOnline": True,
        "stock": "Available",
        "categoryPath": (
            "Home Page/Electronics/Computers, Laptops and Tablets/"
            "Laptops/HP Laptops"
        ),
        "selectedOffer": {
            "offerId": "offer-424242",
            "currentPrice": 15.00,
            "wasPrice": 60.00,
        },
        "offers": [
            {
                "offerId": "sibling-walmart-1",
                "currentPrice": 9.99,
                "sellerName": "Walmart.com",
                "freeShipping": True,
            }
        ],
    }
    result = _enrich(payload)

    main = result.candidates[0]
    assert main.seller_name in {None, ""}
    assert not main.variant_attributes.get("selectedOfferSeller")

    siblings = _siblings_by_offer_id(result)
    assert set(siblings) == {"sibling-walmart-1"}
    assert siblings["sibling-walmart-1"].seller_name == "Walmart.com"
    assert siblings["sibling-walmart-1"].current_price == 9.99


# ------------------------------------------------------------------ recheck


def _stub_registry(monkeypatch, payload: dict) -> FakeDetailProvider:
    live = FakeDetailProvider({ITEM_ID: payload})
    monkeypatch.setattr(provider_registry, "get", lambda key: live)
    return live


def test_live_recheck_accepts_unchanged_sibling(monkeypatch) -> None:
    sibling = _siblings_by_offer_id(_enrich(_laptop_payload()))["sibling-deal-1"]
    _stub_registry(monkeypatch, _laptop_payload())
    reason = asyncio.run(extreme.live_extreme_offer_rejection_reason(sibling))
    assert reason is None


def test_live_recheck_rejects_moved_sibling_price(monkeypatch) -> None:
    sibling = _siblings_by_offer_id(_enrich(_laptop_payload()))["sibling-deal-1"]
    changed = _laptop_payload()
    for offer in changed["offers"]:
        if offer["offerId"] == "sibling-deal-1":
            offer["currentPrice"] = 29.99
    _stub_registry(monkeypatch, changed)
    reason = asyncio.run(extreme.live_extreme_offer_rejection_reason(sibling))
    assert reason == "live_price_changed"


def test_live_recheck_rejects_vanished_sibling(monkeypatch) -> None:
    sibling = _siblings_by_offer_id(_enrich(_laptop_payload()))["sibling-deal-1"]
    gone = _laptop_payload()
    gone["offers"] = [
        o for o in gone["offers"] if o["offerId"] != "sibling-deal-1"
    ]
    _stub_registry(monkeypatch, gone)
    reason = asyncio.run(extreme.live_extreme_offer_rejection_reason(sibling))
    assert reason == "live_offer_or_variant_changed"


def test_live_recheck_rejects_swapped_sibling_seller(monkeypatch) -> None:
    sibling = _siblings_by_offer_id(_enrich(_laptop_payload()))["sibling-deal-1"]
    swapped = _laptop_payload()
    for offer in swapped["offers"]:
        if offer["offerId"] == "sibling-deal-1":
            offer["sellerName"] = "OtherSeller"
            offer["sellerId"] = "seller-999"
    _stub_registry(monkeypatch, swapped)
    reason = asyncio.run(extreme.live_extreme_offer_rejection_reason(sibling))
    assert reason == "live_offer_or_variant_changed"


# ----------------------------------------------------------------- delivery


class _FakeUser:
    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=1)


@pytest.fixture(autouse=True)
def _dm_schema_flags(monkeypatch):
    from sniperplug.services import dm_deal_alerts as alerts
    from sniperplug.services import dm_delivery_policy as policy

    monkeypatch.setattr(alerts, "_SCHEMA_READY", False)
    monkeypatch.setattr(policy, "_SCHEMA_READY", False)


async def _enrich_async(payload: dict):
    provider = FakeDetailProvider({ITEM_ID: payload})
    return await enrich_walmart_exact_prices(
        [_seed_candidate()], provider=provider, limit=1
    )


@pytest.mark.asyncio
async def test_sibling_lead_is_dmed_once_to_opted_in_subscriber(monkeypatch) -> None:
    result = await _enrich_async(_laptop_payload())
    _stub_registry(monkeypatch, _laptop_payload())

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    db = SimpleNamespace(require_conn=lambda: conn)
    user = _FakeUser()
    try:
        await save_dm_deal_alert_preference(
            db,
            DmDealAlertPreference(
                user_id=7,
                enabled=True,
                min_discount=20,
                categories=("brand:hp",),
            ),
        )
        bot = SimpleNamespace(db=db, get_user=lambda user_id: user, fetch_user=None)

        first = await extreme.deliver_sibling_offer_leads(
            bot, db, result.sibling_candidates
        )
        assert first["dm_sent"] == 1, first
        assert len(user.sent) == 1
        embed = user.sent[0]["embed"]
        text = " ".join(
            [str(embed.title), str(embed.footer.text or "")]
            + [f"{f.name} {f.value}" for f in embed.fields]
        )
        assert "NOT a verified markdown" in text
        assert "$9.99" in text

        # Delivery receipts dedupe: a second pass sends nothing again.
        second = await extreme.deliver_sibling_offer_leads(
            bot, db, result.sibling_candidates
        )
        assert second["dm_sent"] == 0
        assert second["dm_skipped_duplicate"] == 1
        assert len(user.sent) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_delivery_ignores_candidates_that_are_not_siblings(monkeypatch) -> None:
    result = await _enrich_async(_laptop_payload())
    _stub_registry(monkeypatch, _laptop_payload())

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    db = SimpleNamespace(require_conn=lambda: conn)
    user = _FakeUser()
    try:
        await save_dm_deal_alert_preference(
            db,
            DmDealAlertPreference(
                user_id=7,
                enabled=True,
                min_discount=20,
                categories=("brand:hp",),
            ),
        )
        bot = SimpleNamespace(db=db, get_user=lambda user_id: user, fetch_user=None)
        totals = await extreme.deliver_sibling_offer_leads(
            bot, db, result.candidates
        )
        assert totals["dm_sent"] == 0
        assert user.sent == []
    finally:
        await conn.close()


# ------------------------------------------------------------------- wiring


def test_autoscan_routes_sibling_candidates_into_the_lead_flow() -> None:
    source = Path(
        "sniperplug/services/autoscan_observed_price_memory.py"
    ).read_text(encoding="utf-8")
    assert "exact_prices.sibling_candidates" in source
    assert "deliver_sibling_offer_leads" in source
