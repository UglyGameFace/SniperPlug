"""Sibling gap leads: a cheap Like New third-party offer behind a
normal main-offer price.

The canonical case is the owner's Galaxy Tab S9 Wi-Fi, bought for $330
as a third-party Like New offer while the item's main offer sat at its
normal price. PR #389 taught the bot to *read* sibling offers, but its
lead gates compare a price only against the item's list price: $330 is
far above the $10 extreme ceiling and nowhere near 20% of a $749.99
list, so the Tab S9 shape fired nothing.

The gap gate compares the sibling against the *main offer's* price:
main >= $50, sibling <= 60% of main, at least $75 of gap, an
independently substantial product, and a condition of New, Like New,
or Open Box. The lead is DM-only (through deliver_sibling_offer_leads,
like every sibling lead), states both prices plus seller and
condition, and claims no was-price, discount, or verified markdown.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiosqlite
import discord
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

ITEM_ID = "777001"
TITLE = "Samsung Galaxy Tab S9 11-inch Tablet 128GB Wi-Fi Graphite"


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
        title=TITLE,
        product_url=f"https://www.walmart.com/ip/{ITEM_ID}",
        current_price=649.00,
        api_current_price=649.00,
        product_id=ITEM_ID,
        product_id_type="sku",
        sku=ITEM_ID,
        selected_offer_id=ITEM_ID,
        variant_attributes={"finderSourceQuery": "galaxy tab s9"},
        signals=["tablet"],
    )


def _tab_payload(sibling: dict | None = None, *, title: str = TITLE) -> dict:
    offers = [
        {
            "offerId": "main-offer-1",
            "currentPrice": 649.00,
            "sellerName": "Walmart.com",
        }
    ]
    if sibling is not None:
        offers.append(sibling)
    return {
        "itemId": int(ITEM_ID),
        "name": title,
        "salePrice": 649.00,
        "msrp": 749.99,
        "listPrice": 749.99,
        "sellerName": "Walmart",
        "availableOnline": True,
        "stock": "Available",
        "categoryPath": "Home Page/Electronics/Computers, Laptops and Tablets/Tablets/Samsung Tablets",
        "selectedOffer": {
            "offerId": "main-offer-1",
            "currentPrice": 649.00,
            "sellerName": "Walmart.com",
        },
        "offers": offers,
    }


def _likenew_sibling(**overrides) -> dict:
    sibling = {
        "offerId": "sibling-tab-330",
        "currentPrice": 330.00,
        "sellerName": "TechResale Co",
        "sellerId": "seller-330",
        "freeShipping": True,
        "marketplace": True,
        "condition": "Like New",
    }
    sibling.update(overrides)
    return sibling


def _enrich(payload: dict):
    provider = FakeDetailProvider({ITEM_ID: payload})
    return asyncio.run(
        enrich_walmart_exact_prices([_seed_candidate()], provider=provider, limit=1)
    )


def _only_sibling(payload: dict) -> SourceCandidate:
    result = _enrich(payload)
    assert len(result.sibling_candidates) == 1
    return result.sibling_candidates[0]


# --------------------------------------------------------------------- gap


def test_tab_s9_likenew_sibling_surfaces_as_gap_lead() -> None:
    sibling = _only_sibling(_tab_payload(_likenew_sibling()))

    assert is_sibling_offer_candidate(sibling)
    assert sibling.seller_name == "TechResale Co"
    assert sibling.condition == "Like New"
    assert sibling.variant_attributes["siblingOfferMainPrice"] == "649.00"

    # The pre-existing gates see nothing here — that was the blind spot:
    # $330 is above the $10 extreme ceiling and far from 20% of the
    # $749.99 list.
    assert extreme.build_extreme_price_card(sibling) is None
    assert build_underprice_lead_card(sibling) is None

    card = extreme.build_sibling_gap_lead_card(sibling)
    assert card is not None
    assert card.embed.color == discord.Color.orange()
    assert card.embed.title.startswith("⚠️ UNVERIFIED LEAD — not a verified deal:")
    text = " ".join(
        [str(card.embed.title), str(card.embed.footer.text or "")]
        + [f"{f.name} {f.value}" for f in card.embed.fields]
    )
    assert "TechResale Co" in text
    assert "Like New" in text
    assert "$330.00" in text
    assert "$649.00" in text
    assert "NOT a verified markdown" in text
    assert "% off" not in text.lower()


def test_gap_lead_also_fires_for_new_and_open_box() -> None:
    for condition in ("New", "Open Box"):
        sibling = _only_sibling(
            _tab_payload(_likenew_sibling(condition=condition))
        )
        card = extreme.build_sibling_gap_lead_card(sibling)
        assert card is not None, condition
        text = str(card.embed.to_dict())
        assert condition in text


def test_gap_lead_rejects_damaged_or_for_parts_sibling() -> None:
    for condition in ("For Parts", "Damaged", "Used - Acceptable"):
        sibling = _only_sibling(
            _tab_payload(_likenew_sibling(condition=condition))
        )
        assert extreme.build_sibling_gap_lead_card(sibling) is None, condition
        assert (
            extreme.sibling_gap_rejection_reason(sibling)
            == "no_sibling_gap_evidence"
        ), condition


def test_gap_lead_rejects_small_gap_and_normal_priced_sibling() -> None:
    pricey = _only_sibling(
        _tab_payload(_likenew_sibling(currentPrice=600.00))
    )
    assert extreme.build_sibling_gap_lead_card(pricey) is None
    # 55% of main but only a $55 absolute gap on a cheaper main offer:
    # below the $75 savings floor.
    cheap_main = _tab_payload(_likenew_sibling(currentPrice=45.00))
    cheap_main["salePrice"] = 100.00
    cheap_main["selectedOffer"]["currentPrice"] = 100.00
    cheap_main["offers"][0]["currentPrice"] = 100.00
    sibling = _only_sibling(cheap_main)
    assert extreme.build_sibling_gap_lead_card(sibling) is None


def test_gap_lead_rejects_accessory_item() -> None:
    payload = _tab_payload(
        _likenew_sibling(), title="Samsung Galaxy Tab S9 Case Cover"
    )
    result = _enrich(payload)
    for sibling in result.sibling_candidates:
        assert extreme.build_sibling_gap_lead_card(sibling) is None


def test_main_offer_candidate_is_never_a_gap_lead() -> None:
    result = _enrich(_tab_payload(_likenew_sibling()))
    main = result.candidates[0]
    assert extreme.build_sibling_gap_lead_card(main) is None
    assert extreme.sibling_gap_rejection_reason(main) == "not_sibling_offer"


# ---------------------------------------------------------------- delivery


@pytest.fixture(autouse=True)
def _dm_schema_flags(monkeypatch):
    from sniperplug.services import dm_deal_alerts as alerts
    from sniperplug.services import dm_delivery_policy as policy

    monkeypatch.setattr(alerts, "_SCHEMA_READY", False)
    monkeypatch.setattr(policy, "_SCHEMA_READY", False)


class _FakeUser:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, **kwargs):
        self.sent.append(kwargs)


def _stub_registry(monkeypatch, payload: dict) -> FakeDetailProvider:
    live = FakeDetailProvider({ITEM_ID: payload})
    monkeypatch.setattr(provider_registry, "get", lambda key: live)
    return live


@pytest.mark.asyncio
async def test_gap_lead_is_dmed_to_brand_subscriber(monkeypatch) -> None:
    payload = _tab_payload(_likenew_sibling())
    result = await enrich_walmart_exact_prices(
        [_seed_candidate()],
        provider=FakeDetailProvider({ITEM_ID: payload}),
        limit=1,
    )
    _stub_registry(monkeypatch, payload)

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
                categories=("brand:samsung",),
            ),
        )
        bot = SimpleNamespace(db=db, get_user=lambda user_id: user, fetch_user=None)
        totals = await extreme.deliver_sibling_offer_leads(
            bot, db, result.sibling_candidates
        )
        assert totals["dm_sent"] == 1, totals
        assert len(user.sent) == 1
        embed = user.sent[0]["embed"]
        text = " ".join(
            [str(embed.title), str(embed.footer.text or "")]
            + [f"{f.name} {f.value}" for f in embed.fields]
        )
        assert "Like New" in text
        assert "TechResale Co" in text
        assert "NOT a verified markdown" in text
    finally:
        await conn.close()


async def _only_sibling_async(payload: dict) -> SourceCandidate:
    result = await enrich_walmart_exact_prices(
        [_seed_candidate()],
        provider=FakeDetailProvider({ITEM_ID: payload}),
        limit=1,
    )
    assert len(result.sibling_candidates) == 1
    return result.sibling_candidates[0]


@pytest.mark.asyncio
async def test_gap_lead_live_recheck_rejects_moved_price(monkeypatch) -> None:
    sibling = await _only_sibling_async(_tab_payload(_likenew_sibling()))
    moved = _tab_payload(_likenew_sibling(currentPrice=620.00))
    _stub_registry(monkeypatch, moved)
    reason = await extreme.live_extreme_offer_rejection_reason(
        sibling, sibling_gap=True
    )
    assert reason == "live_price_changed"


@pytest.mark.asyncio
async def test_gap_lead_live_recheck_accepts_unchanged(monkeypatch) -> None:
    payload = _tab_payload(_likenew_sibling())
    sibling = await _only_sibling_async(payload)
    _stub_registry(monkeypatch, payload)
    reason = await extreme.live_extreme_offer_rejection_reason(
        sibling, sibling_gap=True
    )
    assert reason is None
