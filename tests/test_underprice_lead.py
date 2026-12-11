"""First-party underprice leads: the mirror of the listing-error lane.

Battlefield 2042 (Walmart item 599917754) sat at an exact-verified
$2.97 on 2026-11-21 with Walmart's own list price at $69.99, sold by
Walmart.com, and no was-price anywhere. Every existing lane missed it
by design:

* no was-price, and the list price at a 23x ratio is discarded as a
  "suspicious reference" for verified-markdown purposes;
* a fresh database has no stable observed price to drop against;
* the public extreme-price lane excludes game software/digital goods
  and sub-$100 list prices (``insufficient_value_evidence``);
* the listing-error detector needs the listing to contradict itself —
  this listing is internally consistent.

The underprice lane closes exactly that hole, as a DM-only speculative
lead: exact-verified price at or below 20% of Walmart's own list price
(>= $50), sold by Walmart or a platform owner's store, screened against
accessories / consumables / MSRP-inflated departments. Personal
matching ranks it like an evidence-backed listing lead — implied gap
versus the list price on the price-mistake route, all guards unchanged.
It is never posted publicly and never claims a verified discount.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import aiosqlite
import pytest

from sniperplug.models.candidate import SourceCandidate
from sniperplug.services import walmart_extreme_price_fanout as extreme
from sniperplug.services.autoscan_live_guild_reconciliation import (
    LiveAutoScanGuild,
    LiveGuildLoadResult,
)
from sniperplug.services.dm_deal_alerts import (
    DmDealAlertPreference,
    save_dm_deal_alert_preference,
)
from sniperplug.services.dm_deal_matching import match_dm_deal
from sniperplug.services.dm_deal_routes import dm_route_tokens
from sniperplug.services.underprice_lead import (
    build_underprice_lead_card,
    underprice_lead_reference,
)
from sniperplug.services.walmart_exact_verification_queue import (
    QUEUE_TABLE,
    _candidate_snapshot,
    ensure_walmart_exact_verification_queue,
)


ITEM_ID = "599917754"


def _bf2042_candidate(**overrides) -> SourceCandidate:
    base = dict(
        source_key="walmart_exact_detail_queue",
        retailer="Walmart",
        title="Battlefield 2042 - Xbox Series X|S, Xbox One [Digital]",
        product_url=f"https://www.walmart.com/ip/{ITEM_ID}",
        direct_product_url=f"https://www.walmart.com/ip/{ITEM_ID}",
        current_price=2.97,
        api_current_price=2.97,
        product_id=ITEM_ID,
        product_id_type="sku",
        sku=ITEM_ID,
        selected_offer_id="D4FF50EB09224E378F27E8533147310F",
        seller_name="Walmart.com",
        fulfillment_type="online",
        stock_status="Available",
        can_add_to_cart=True,
        variant_attributes={
            "seller": "Walmart.com",
            "walmartSeller": "yes",
            "exactDetailItemId": ITEM_ID,
            "exactDetailPriceProof": "yes",
            "referenceContextPrice": "69.99",
            "referenceContextSource": "msrp",
            "categoryPath": (
                "Home Page/Video Games/Xbox/Xbox Series X|S/"
                "Xbox Games/Xbox Series X|S Games"
            ),
            "availableOnline": "true",
        },
    )
    base.update(overrides)
    return SourceCandidate(**base)


def _with_attrs(candidate: SourceCandidate, **attrs) -> SourceCandidate:
    merged = dict(candidate.variant_attributes or {})
    merged.update(attrs)
    candidate.variant_attributes = merged
    return candidate


# ---------------------------------------------------------------- detector


def test_bf2042_shape_is_an_underprice_lead() -> None:
    # Digital game software is exactly what the public lane excludes;
    # this DM-only lane exists for it.
    assert underprice_lead_reference(_bf2042_candidate()) == 69.99


def test_platform_owner_seller_qualifies() -> None:
    candidate = _with_attrs(
        _bf2042_candidate(seller_name="Microsoft"),
        seller="Microsoft",
        walmartSeller="no",
    )
    assert underprice_lead_reference(candidate) == 69.99


def test_unknown_marketplace_seller_rejected() -> None:
    candidate = _with_attrs(
        _bf2042_candidate(seller_name="BargainDeals4U"),
        seller="BargainDeals4U",
        walmartSeller="no",
    )
    assert underprice_lead_reference(candidate) is None


def test_requires_exact_detail_proof() -> None:
    candidate = _with_attrs(_bf2042_candidate(), exactDetailPriceProof="no")
    assert underprice_lead_reference(candidate) is None


def test_ratio_gate() -> None:
    # $20 against a $69.99 list is 29% — a deep sale shape, not an
    # error shape. No lead.
    candidate = _bf2042_candidate(current_price=20.00, api_current_price=20.00)
    assert underprice_lead_reference(candidate) is None


def test_list_price_floor() -> None:
    candidate = _with_attrs(
        _bf2042_candidate(), referenceContextPrice="39.99"
    )
    assert underprice_lead_reference(candidate) is None


def test_msrp_inflated_department_rejected() -> None:
    candidate = _bf2042_candidate(
        title="Women's 14K Gold Necklace - 18 inch",
    )
    candidate = _with_attrs(candidate, referenceContextPrice="200.00")
    candidate.current_price = 9.99
    candidate.api_current_price = 9.99
    assert underprice_lead_reference(candidate) is None


def test_accessory_rejected() -> None:
    candidate = _bf2042_candidate(title="Xbox Series X Controller Case")
    assert underprice_lead_reference(candidate) is None


def test_consumable_rejected() -> None:
    candidate = _bf2042_candidate(title="Tide Laundry Detergent 150 oz")
    candidate = _with_attrs(candidate, referenceContextPrice="120.00")
    candidate.current_price = 10.00
    candidate.api_current_price = 10.00
    assert underprice_lead_reference(candidate) is None


def test_not_buyable_rejected() -> None:
    assert (
        underprice_lead_reference(_bf2042_candidate(can_add_to_cart=False))
        is None
    )
    assert (
        underprice_lead_reference(_bf2042_candidate(stock_status="Out of Stock"))
        is None
    )


def test_no_list_reference_rejected() -> None:
    candidate = _with_attrs(_bf2042_candidate(), referenceContextPrice="")
    assert underprice_lead_reference(candidate) is None


# ------------------------------------------------------- $99.99 fallback


def _pen_candidate(**overrides) -> SourceCandidate:
    """The exact live shape behind Felix's 2026-11-23 screenshot:
    Pen+Gear pens (item 428327170) at their everyday $2.94, with
    Walmart's API returning a $99.99 'list' the product page never
    shows (no was-price; the 5-pack is $14.70 = 5 x $2.94)."""

    base = dict(
        title=(
            "Pen+Gear Retractable Ballpoint Pens, Medium Point, 1.0 mm, "
            "Black Ink, 8 Count"
        ),
        current_price=2.94,
        api_current_price=2.94,
    )
    base.update(overrides)
    candidate = _bf2042_candidate(**base)
    return _with_attrs(
        candidate,
        referenceContextPrice="99.99",
        categoryPath=(
            "Home Page/Office Supplies/Office Supplies & School "
            "Supplies by Brand/Pen+Gear/Pen+Gear Writing Utensils"
        ),
    )


def test_pen_gear_pens_are_not_an_underprice_lead() -> None:
    assert underprice_lead_reference(_pen_candidate()) is None
    assert build_underprice_lead_card(_pen_candidate()) is None


def test_placeholder_9999_list_rejected_for_any_product() -> None:
    # The sentinel alone must kill it, even for the Battlefield shape
    # that legitimately fires at a real $69.99 / $61.59 list.
    candidate = _with_attrs(
        _bf2042_candidate(), referenceContextPrice="99.99"
    )
    assert underprice_lead_reference(candidate) is None


def test_placeholder_value_skipped_for_a_real_list_behind_it() -> None:
    from sniperplug.services.walmart_extreme_price_signals import (
        walmart_listed_reference,
    )

    candidate = _with_attrs(
        _bf2042_candidate(),
        msrp="99.99",
        referenceContextPrice="",
        listPrice="129.99",
    )
    assert walmart_listed_reference(candidate) == 129.99
    only_placeholder = _with_attrs(
        _bf2042_candidate(),
        msrp="99.99",
        referenceContextPrice="",
        listPrice="",
    )
    assert walmart_listed_reference(only_placeholder) is None


def test_office_supplies_rejected_even_with_a_non_placeholder_list() -> None:
    # Stationery screen on its own: a $59.99 list is not the sentinel,
    # so only the low-ticket-supplies rule can reject this.
    candidate = _with_attrs(
        _pen_candidate(), referenceContextPrice="59.99"
    )
    assert underprice_lead_reference(candidate) is None


def test_office_category_alone_rejected() -> None:
    candidate = _bf2042_candidate(
        title="Desktop Manual Tape Dispenser, 1 in Core, Black",
        current_price=5.99,
        api_current_price=5.99,
    )
    candidate = _with_attrs(
        candidate,
        referenceContextPrice="59.99",
        categoryPath="Home Page/Office Supplies/Desk Accessories",
    )
    assert underprice_lead_reference(candidate) is None


# ------------------------------------------------- round 2: fake-list classes
# Real shapes from the saved 2026-11-23 fire set (live bridge DB replay):
# after the $99.99/stationery fix the lane still fired on 20 saved rows,
# 15 of them gift cards, food/grocery or cleaning chemicals against
# inflated non-placeholder lists. Felix ordered those classes killed.


def _saved_fire_candidate(title, price, listed, category):
    candidate = _bf2042_candidate(
        title=title, current_price=price, api_current_price=price
    )
    return _with_attrs(
        candidate,
        referenceContextPrice=str(listed),
        categoryPath=category,
    )


def test_gift_card_denomination_menu_is_not_an_underprice_lead() -> None:
    # Item 1035672794: a $5 denomination option against the largest
    # denomination returned as the "list".
    candidate = _saved_fire_candidate(
        "Wonderful Mom Walmart Gift Card",
        5.0,
        500.01,
        "Home Page/Gifts & Registry/Gift Cards/Shop Gift Cards by Format/"
        "Plastic Gift Cards/Walmart Plastic Gift Cards/"
        "All Walmart Plastic Gift Cards",
    )
    assert underprice_lead_reference(candidate) is None
    assert build_underprice_lead_card(candidate) is None


def test_egift_card_rejected_on_title_and_category() -> None:
    candidate = _saved_fire_candidate(
        "Basic Blue Walmart eGift Card [Email Delivery]",
        5.0,
        50.0,
        "Home Page/Gifts & Registry/Gift Cards/Shop by Occasion/"
        "Graduation Gift Cards",
    )
    assert underprice_lead_reference(candidate) is None


def test_soup_with_absurd_list_is_not_an_underprice_lead() -> None:
    # Item 10321692: everyday $1.96 soup against a $402.99 list.
    candidate = _saved_fire_candidate(
        "Campbell's Condensed Golden Mushroom Soup, 10.5 oz Can",
        1.96,
        402.99,
        "Home Page/Food/Pantry/Soup/Condensed Soup",
    )
    assert underprice_lead_reference(candidate) is None


def test_seasoning_with_absurd_list_is_not_an_underprice_lead() -> None:
    # Item 379517847: $0.48 seasoning against a $1,149.99 list — the
    # category screen alone kills it, no price ceiling needed.
    candidate = _saved_fire_candidate(
        "Great Value Taco Seasoning Mix, Original, 1 oz",
        0.48,
        1149.99,
        "Home Page/Food/Pantry/Tex Mex",
    )
    assert underprice_lead_reference(candidate) is None


def test_pet_food_is_food_even_under_a_pets_category() -> None:
    # Item 637083809: categoryPath sits under Pets, not Food.
    candidate = _saved_fire_candidate(
        "Freshpet Healthy & Natural Grain Free Small Dogs/Breeds Dog Food, "
        "Fresh Chicken Recipe, 1lb",
        6.87,
        89.88,
        "Home Page/Pets/Pets Subscription",
    )
    assert underprice_lead_reference(candidate) is None


def test_bleach_is_not_an_underprice_lead() -> None:
    # Item 883632494: everyday $6.26 bleach against a $113.99 list.
    candidate = _saved_fire_candidate(
        "Clorox No Splash Bleach, 77 fl oz",
        6.26,
        113.99,
        "Home Page/Household Essentials/Laundry/Bleach/Clorox Bleach",
    )
    assert underprice_lead_reference(candidate) is None
    assert build_underprice_lead_card(candidate) is None


def test_drain_cleaner_is_not_an_underprice_lead() -> None:
    candidate = _saved_fire_candidate(
        "Drano Max Gel Drain Clog Remover, 80 oz, 1 Count",
        9.47,
        108.21,
        "Home Page/Household Essentials/Cleaning Supplies/Drain Cleaners/"
        "Drain Cleaners",
    )
    assert underprice_lead_reference(candidate) is None


def test_food_processor_appliance_is_not_food() -> None:
    # The food category screen is segment-anchored: a kitchen appliance
    # under Kitchen & Dining must not be mistaken for grocery.
    candidate = _saved_fire_candidate(
        "Ninja Professional Food Processor, 1000W, Black",
        19.99,
        199.99,
        "Home Page/Kitchen & Dining/Small Kitchen Appliances/"
        "Food Processors",
    )
    assert underprice_lead_reference(candidate) == 199.99


# --------------------------------------- round 3: accessories + health
# The last two bogus rows in the saved 2026-11-23 fire set: an
# electronics accessory (the durable-type lists treat headsets as
# primary products, so the H390 walked past every screen) and a health
# consumable, both against inflated lists. Felix ordered both classes
# killed in the list-price-only lane; primary hardware — consoles,
# phones, laptops, TVs, and the Battlefield game — must stay.


def test_headset_with_inflated_list_is_not_an_underprice_lead() -> None:
    # Item 43841325, exact saved shape: everyday $29.56 street price
    # against a $240 "list".
    candidate = _saved_fire_candidate(
        "Logitech H390 Wired USB Headset, Stereo Headphones with "
        "Noise-Cancelling Microphone, USB, In-Line Controls, Black "
        "(981-000310)",
        29.56,
        240.0,
        "Home Page/Electronics/Computers, Laptops and Tablets/"
        "Computer Accessories/Audio & Video Components/"
        "All PC Microphones",
    )
    assert underprice_lead_reference(candidate) is None
    assert build_underprice_lead_card(candidate) is None


def test_accessory_category_leaf_alone_rejected() -> None:
    # No accessory noun in the title: the category leaf ("All PC
    # Microphones") names the accessory.
    candidate = _saved_fire_candidate(
        "Logitech H390 Wired USB Audio, Black (981-000310)",
        29.56,
        240.0,
        "Home Page/Electronics/Computers, Laptops and Tablets/"
        "Computer Accessories/Audio & Video Components/"
        "All PC Microphones",
    )
    assert underprice_lead_reference(candidate) is None


def test_eye_ointment_with_absurd_list_is_not_an_underprice_lead() -> None:
    # Item 817546825, exact saved shape: $11.26 against a $1,149.99 list.
    candidate = _saved_fire_candidate(
        "GenTeal Tears Lubricant Night-Time Dry Eye Ointment for "
        "Severe Dryness, 3.5 g",
        11.26,
        1149.99,
        "Home Page/Health and Medicine/Eye Care/Itchy Eyes",
    )
    assert underprice_lead_reference(candidate) is None
    assert build_underprice_lead_card(candidate) is None


def test_health_consumable_category_alone_rejected() -> None:
    candidate = _saved_fire_candidate(
        "Equate Lubricant Drops, 0.5 fl oz",
        4.94,
        120.0,
        "Home Page/Health and Medicine/Eye Care/Contact Lens Care",
    )
    assert underprice_lead_reference(candidate) is None


def test_prepaid_phone_still_fires() -> None:
    # Item 18608023851, exact saved shape: a plausibly real prepaid
    # discount. The category ancestry is not the leaf, and a phone is
    # primary hardware, not an accessory.
    candidate = _saved_fire_candidate(
        "Straight Talk Motorola Moto G Power 2026, 5G, 128GB, Brown - "
        "Prepaid Smartphone [Locked to Straight Talk]",
        29.88,
        179.0,
        "Home Page/Cell Phones/Shop Phones by Operating System/"
        "Android/Prepaid Android phones",
    )
    assert underprice_lead_reference(candidate) == 179.0


def test_postpaid_phone_still_fires() -> None:
    # Item 20401621494, exact saved shape.
    candidate = _saved_fire_candidate(
        "T-Mobile Postpaid Moto G Play 2026 64GB Pantone Tapestry",
        2.0,
        219.0,
        "Home Page/Cell Phones/Phones With Plans/Postpaid Phones/"
        "All Postpaid Phones",
    )
    assert underprice_lead_reference(candidate) == 219.0


def test_console_still_fires() -> None:
    candidate = _saved_fire_candidate(
        "Sony PlayStation 5 Console (Disc Edition)",
        49.99,
        499.99,
        "Home Page/Video Games/PlayStation/PlayStation 5/"
        "PlayStation 5 Consoles",
    )
    assert underprice_lead_reference(candidate) == 499.99


def test_console_bundle_with_headset_still_fires() -> None:
    # An accessory named only in a trailing "with ..." clause is an
    # included extra, not the product: the bundle is a console lead.
    candidate = _saved_fire_candidate(
        "Xbox Series X Console with Headset Bundle",
        49.99,
        499.99,
        "Home Page/Video Games/Xbox/Xbox Series X|S/"
        "Xbox Series X|S Consoles",
    )
    assert underprice_lead_reference(candidate) == 499.99


def test_eye_ointment_also_dead_in_listed_price_anomaly() -> None:
    # The same health screen guards the page-price lane's
    # non-hardware branch (rounds 1-2 placement).
    from sniperplug.services.walmart_extreme_price_signals import (
        listed_price_anomaly,
    )

    candidate = _saved_fire_candidate(
        "GenTeal Tears Lubricant Night-Time Dry Eye Ointment for "
        "Severe Dryness, 3.5 g",
        11.26,
        1149.99,
        "Home Page/Health and Medicine/Eye Care/Itchy Eyes",
    )
    assert listed_price_anomaly(candidate) is None


def test_laptop_still_fires() -> None:
    candidate = _saved_fire_candidate(
        "HP Pavilion 15.6 inch Laptop, Intel Core i7, 16GB RAM, "
        "512GB SSD",
        89.99,
        899.99,
        "Home Page/Electronics/Computers, Laptops and Tablets/"
        "Laptops/HP Laptops",
    )
    assert underprice_lead_reference(candidate) == 899.99


# ---------------------------------------------------------------- card


def test_card_is_labelled_speculative_and_claims_no_discount() -> None:
    card = build_underprice_lead_card(_bf2042_candidate())
    assert card is not None
    assert card.underprice_lead is True
    assert card.should_alert is True
    assert card.embed.title.startswith("⚠️ UNVERIFIED LEAD — not a verified deal:")
    text = " ".join(
        [str(card.embed.title), str(card.embed.footer.text or "")]
        + [f"{f.name} {f.value}" for f in card.embed.fields]
    )
    assert "NOT a verified markdown" in text
    assert "$2.97" in text
    assert "$69.99" in text
    assert "unverified" in text
    # The scout card's derived percentage framing must be gone: the only
    # numbers presented are the two prices themselves.
    assert "Scout price" not in text
    assert "% OFF" not in text.upper().replace("NOT A VERIFIED", "")


def test_card_none_when_detector_fails() -> None:
    candidate = _with_attrs(
        _bf2042_candidate(seller_name="BargainDeals4U"),
        seller="BargainDeals4U",
        walmartSeller="no",
    )
    assert build_underprice_lead_card(candidate) is None


# ---------------------------------------------------------------- matching


def _felix_pref(**overrides) -> DmDealAlertPreference:
    categories = tuple(
        list(dm_route_tokens(("price_glitch", "hot_deals")))
        + [
            "tools", "cpus", "fragrance_beauty", "gold_jewelry", "ssds",
            "mobile_accessories", "apple", "brand_direct_electronics",
            "gpus", "watches", "motor_oil", "ram", "walmart_cash",
            "flip_profit:3000",
        ]
    )
    base = dict(
        user_id=629459300854661120,
        enabled=True,
        min_discount=50,
        categories=categories,
    )
    base.update(overrides)
    return DmDealAlertPreference(**base)


def test_felix_shaped_subscriber_matches_bf2042_lead() -> None:
    card = build_underprice_lead_card(_bf2042_candidate())
    assert card is not None
    decision = match_dm_deal(_felix_pref(), card)
    assert decision.matched, decision.reason
    assert "Underprice lead" in decision.reason
    assert "implied gap vs $69.99 Walmart list price" in decision.reason
    assert "not a verified markdown" in decision.reason
    assert "meets your 50% floor" in decision.reason
    assert "route" in decision.reason


def test_underprice_lead_route_off_no_dm() -> None:
    card = build_underprice_lead_card(_bf2042_candidate())
    pref = _felix_pref(
        categories=tuple(dm_route_tokens(("hot_deals",))) + ("gpus",)
    )
    decision = match_dm_deal(pref, card)
    assert not decision.matched


def test_underprice_lead_below_floor_no_dm() -> None:
    # A qualifying lead with a smaller implied gap: $12.59 against the
    # $69.99 list is an 82% gap — still an error shape for the detector
    # (<= 20% of list), but under a 95% subscriber floor it must not DM.
    # (Preference floors are capped at 95 by normalization.)
    candidate = _bf2042_candidate(current_price=12.59, api_current_price=12.59)
    card = build_underprice_lead_card(candidate)
    assert card is not None
    decision = match_dm_deal(_felix_pref(min_discount=95), card)
    assert not decision.matched
    assert "below the required 95%" in decision.reason


def test_underprice_lead_respects_flip_profit_floor() -> None:
    # Route-only match (no category/product layer): the price-mistake
    # profit floor applies to the implied spread, exactly as for
    # referenced deals. $67.02 of implied savings clears a $30 floor
    # but not an $80 floor.
    card = build_underprice_lead_card(_bf2042_candidate())
    categories = tuple(
        list(dm_route_tokens(("price_glitch", "hot_deals")))
        + ["flip_profit:8000"]
    )
    decision = match_dm_deal(_felix_pref(categories=categories), card)
    assert not decision.matched
    assert "price mistake spread" in decision.reason


def test_underprice_lead_respects_max_price_cap() -> None:
    card = build_underprice_lead_card(_bf2042_candidate())
    decision = match_dm_deal(_felix_pref(max_price_cents=200), card)
    assert not decision.matched
    assert "above your maximum" in decision.reason


def test_underprice_card_without_detector_evidence_fails_closed() -> None:
    # A card flagged as an underprice lead whose candidate no longer
    # satisfies the detector (e.g. seller changed) must not become a
    # no-reference interest lead or a referenced deal: it is rejected
    # for incomplete price proof, exactly like an ordinary card.
    candidate = _with_attrs(
        _bf2042_candidate(seller_name="BargainDeals4U"),
        seller="BargainDeals4U",
        walmartSeller="no",
    )
    card = build_underprice_lead_card(_bf2042_candidate())
    assert card is not None
    card.underprice_lead_candidate = candidate
    decision = match_dm_deal(_felix_pref(), card)
    assert not decision.matched
    assert "price proof is incomplete" in decision.reason


# ------------------------------------------------------- seller name forms


def _named(seller: str):
    return SimpleNamespace(seller_name=seller)


def test_same_seller_name_forms() -> None:
    # Walmart's fetch paths record the first-party seller as both
    # "Walmart" and "Walmart.com"; the live re-check must treat those
    # as the same seller in both directions (observed live on item
    # 599917754, where the mismatch rejected a genuine lead).
    assert extreme._same_seller_name(_named("Walmart"), _named("Walmart.com"))
    assert extreme._same_seller_name(_named("Walmart.com"), _named("Walmart"))
    assert extreme._same_seller_name(_named("Microsoft"), _named("Microsoft"))
    assert extreme._same_seller_name(_named("  Microsoft "), _named("microsoft"))


def test_different_seller_names_still_fail() -> None:
    assert not extreme._same_seller_name(_named("Walmart"), _named("Microsoft"))
    assert not extreme._same_seller_name(_named("Walmart.com"), _named("BargainDeals4U"))
    assert not extreme._same_seller_name(_named(""), _named("Walmart"))
    assert not extreme._same_seller_name(_named("Walmart"), _named(""))


# ---------------------------------------------------------------- fanout


@pytest.fixture(autouse=True)
def _fanout_unit_rechecks(monkeypatch):
    """Unit fanout uses static proven snapshots; live-API behavior has
    dedicated coverage in the live recheck functions themselves."""

    async def _verified_extreme(_candidate, *, page_price=False):
        return None

    async def _verified_underprice(_candidate):
        return None

    monkeypatch.setattr(
        extreme, "live_extreme_offer_rejection_reason", _verified_extreme
    )
    monkeypatch.setattr(
        extreme, "live_underprice_rejection_reason", _verified_underprice
    )


class _FakeUser:
    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(id=1)


@pytest.mark.asyncio
async def test_fanout_dms_underprice_lead_and_never_posts_it(monkeypatch) -> None:
    from sniperplug.services import dm_deal_alerts as alerts
    from sniperplug.services import dm_delivery_policy as policy

    alerts._SCHEMA_READY = False
    policy._SCHEMA_READY = False

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    db = SimpleNamespace(require_conn=lambda: conn)
    user = _FakeUser()
    posted_titles: list[str] = []
    try:
        await ensure_walmart_exact_verification_queue(db)
        await extreme.ensure_extreme_tables(db)
        await extreme.set_extreme_alerts_enabled(db, 295, True)
        await save_dm_deal_alert_preference(db, _felix_pref())

        now = datetime.now(timezone.utc).isoformat()
        candidate = _bf2042_candidate()
        await conn.execute(
            f"INSERT INTO {QUEUE_TABLE} "
            "(item_id, first_seen_at, last_seen_at, next_attempt_at, "
            "status, verified_at, exact_current_cents, snapshot_json) "
            "VALUES (?, ?, ?, ?, 'verified_no_reference', ?, 297, ?)",
            (ITEM_ID, now, now, now, now, _candidate_snapshot(candidate)),
        )
        await conn.commit()

        async def fake_live(db_arg, bot_arg, *, required_retailer):
            return LiveGuildLoadResult(guilds=(LiveAutoScanGuild(295, 123),))

        async def fake_post(**kwargs):
            for card in kwargs.get("cards", ()):
                posted_titles.append(str(getattr(card.embed, "title", "")))
            return SimpleNamespace(posted=1, errors=())

        monkeypatch.setattr(extreme, "list_live_public_alert_guilds", fake_live)
        monkeypatch.setattr(extreme, "maybe_post_public_deal_cards", fake_post)
        bot = SimpleNamespace(db=db, get_user=lambda user_id: user, fetch_user=None)

        first = await extreme.fanout_recent_extreme_walmart_prices(bot)
        second = await extreme.fanout_recent_extreme_walmart_prices(bot)

        # DM'd exactly once, to the opted-in price-mistake subscriber.
        assert first["dm_sent"] == 1, first
        assert len(user.sent) == 1
        # Never posted publicly, on either pass.
        assert posted_titles == []
        assert first["posted"] == 0
        # Cursor advanced: the second pass does not re-examine or re-DM.
        assert second["dm_sent"] == 0
        assert len(user.sent) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_fanout_underprice_lead_live_recheck_failure_holds_cursor(
    monkeypatch,
) -> None:
    from sniperplug.services import dm_deal_alerts as alerts
    from sniperplug.services import dm_delivery_policy as policy

    alerts._SCHEMA_READY = False
    policy._SCHEMA_READY = False

    async def _fetch_failed(_candidate):
        return "live_fetch_failed"

    monkeypatch.setattr(
        extreme, "live_underprice_rejection_reason", _fetch_failed
    )

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    db = SimpleNamespace(require_conn=lambda: conn)
    user = _FakeUser()
    try:
        await ensure_walmart_exact_verification_queue(db)
        await extreme.ensure_extreme_tables(db)
        await save_dm_deal_alert_preference(db, _felix_pref())

        now = datetime.now(timezone.utc).isoformat()
        candidate = _bf2042_candidate()
        await conn.execute(
            f"INSERT INTO {QUEUE_TABLE} "
            "(item_id, first_seen_at, last_seen_at, next_attempt_at, "
            "status, verified_at, exact_current_cents, snapshot_json) "
            "VALUES (?, ?, ?, ?, 'verified_no_reference', ?, 297, ?)",
            (ITEM_ID, now, now, now, now, _candidate_snapshot(candidate)),
        )
        await conn.commit()
        bot = SimpleNamespace(db=db, get_user=lambda user_id: user, fetch_user=None)

        first = await extreme.fanout_recent_extreme_walmart_prices(bot)
        second = await extreme.fanout_recent_extreme_walmart_prices(bot)

        # A transient live-check failure must not consume the lead: no
        # DM, and the row is re-examined on the next pass.
        assert first["dm_sent"] == 0
        assert user.sent == []
        assert first["examined"] == 1
        assert second["examined"] == 1
    finally:
        await conn.close()


# ------------------------------------------------------- stable-history gate


from sniperplug.services.underprice_lead import (
    stable_price_history_blocks,
    underprice_history_rejection_reason,
)
from sniperplug.services.walmart_global_offer_memory import (
    GLOBAL_OFFER_MEMORY_TABLE,
    ensure_global_offer_memory_table,
    exact_offer_identity,
)


def _stable_row(**overrides):
    row = {
        "stable_price_cents": 297,
        "stable_seen_count": 3,
        "stable_first_seen_at": "2026-12-01T00:00:00+00:00",
        "stable_last_confirmed_at": "2026-12-03T00:00:00+00:00",
    }
    row.update(overrides)
    return row


def test_stable_history_blocks_everyday_price() -> None:
    # The offer has been confirmed at $2.97 three times across two
    # days: $2.97 is its everyday price, however big the list gap looks.
    assert stable_price_history_blocks(_stable_row(), 2.97)


def test_stable_history_tolerates_one_cent_only() -> None:
    assert stable_price_history_blocks(_stable_row(stable_price_cents=298), 2.97)
    assert stable_price_history_blocks(_stable_row(stable_price_cents=296), 2.97)
    assert not stable_price_history_blocks(_stable_row(stable_price_cents=299), 2.97)


def test_stable_history_needs_three_confirmations() -> None:
    assert not stable_price_history_blocks(_stable_row(stable_seen_count=2), 2.97)


def test_stable_history_needs_a_24h_span() -> None:
    row = _stable_row(
        stable_first_seen_at="2026-12-01T00:00:00+00:00",
        stable_last_confirmed_at="2026-12-01T12:00:00+00:00",
    )
    assert not stable_price_history_blocks(row, 2.97)


def test_stable_history_genuine_drop_still_fires() -> None:
    # Stable at $22.97, now $2.97: a real drop, not an everyday price.
    assert not stable_price_history_blocks(
        _stable_row(stable_price_cents=2297), 2.97
    )


def test_stable_history_missing_evidence_never_blocks() -> None:
    assert not stable_price_history_blocks(None, 2.97)
    assert not stable_price_history_blocks(_stable_row(stable_price_cents=None), 2.97)
    assert not stable_price_history_blocks(
        _stable_row(stable_first_seen_at=None, stable_last_confirmed_at=None),
        2.97,
    )


async def _seed_memory_row(conn, candidate, **stable_overrides) -> None:
    identity = exact_offer_identity(candidate)
    assert identity is not None
    stable = {
        "stable_price_cents": 297,
        "stable_seen_count": 3,
        "stable_first_seen_at": "2026-12-01T00:00:00+00:00",
        "stable_last_confirmed_at": "2026-12-03T00:00:00+00:00",
    }
    stable.update(stable_overrides)
    now = "2026-12-03T00:00:00+00:00"
    await conn.execute(
        f"INSERT INTO {GLOBAL_OFFER_MEMORY_TABLE} ("
        "identity_key, identity_version, item_id, offer_id, seller_key, "
        "variant_key, condition_key, fulfillment_key, current_price_cents, "
        "candidate_price_cents, candidate_seen_count, candidate_first_seen_at, "
        "candidate_last_seen_at, stable_price_cents, stable_seen_count, "
        "stable_first_seen_at, stable_last_confirmed_at, lowest_seen_cents, "
        "first_seen_at, last_seen_at, last_status"
        ") VALUES (?, 'v1', ?, ?, ?, ?, ?, ?, 297, 297, 3, ?, ?, ?, ?, ?, ?, "
        "297, ?, ?, 'same_or_higher')",
        (
            identity.identity_key,
            identity.item_id,
            identity.offer_id,
            identity.seller_key,
            identity.variant_key,
            identity.condition_key,
            identity.fulfillment_key,
            stable["stable_first_seen_at"],
            stable["stable_last_confirmed_at"],
            stable["stable_price_cents"],
            stable["stable_seen_count"],
            stable["stable_first_seen_at"],
            stable["stable_last_confirmed_at"],
            stable["stable_first_seen_at"],
            stable["stable_last_confirmed_at"],
        ),
    )
    await conn.commit()


@pytest.mark.asyncio
async def test_history_gate_blocks_stable_price_lead() -> None:
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    try:
        await ensure_global_offer_memory_table(SimpleNamespace(require_conn=lambda: conn))
        candidate = _bf2042_candidate()
        await _seed_memory_row(conn, candidate)
        reason = await underprice_history_rejection_reason(conn, candidate)
        assert reason == "stable_price_history"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_history_gate_fresh_first_sighting_fires() -> None:
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    try:
        await ensure_global_offer_memory_table(SimpleNamespace(require_conn=lambda: conn))
        candidate = _bf2042_candidate()
        # No memory row at all: the Battlefield shape, must not block.
        assert await underprice_history_rejection_reason(conn, candidate) is None
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_history_gate_genuine_drop_fires() -> None:
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    try:
        await ensure_global_offer_memory_table(SimpleNamespace(require_conn=lambda: conn))
        candidate = _bf2042_candidate()
        await _seed_memory_row(conn, candidate, stable_price_cents=2297)
        assert await underprice_history_rejection_reason(conn, candidate) is None
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_fanout_stable_history_lead_is_not_dmed(monkeypatch) -> None:
    from sniperplug.services import dm_deal_alerts as alerts
    from sniperplug.services import dm_delivery_policy as policy

    alerts._SCHEMA_READY = False
    policy._SCHEMA_READY = False

    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    db = SimpleNamespace(require_conn=lambda: conn)
    user = _FakeUser()
    try:
        await ensure_walmart_exact_verification_queue(db)
        await ensure_global_offer_memory_table(db)
        await extreme.ensure_extreme_tables(db)
        await save_dm_deal_alert_preference(db, _felix_pref())

        now = datetime.now(timezone.utc).isoformat()
        candidate = _bf2042_candidate()
        await _seed_memory_row(conn, candidate)
        await conn.execute(
            f"INSERT INTO {QUEUE_TABLE} "
            "(item_id, first_seen_at, last_seen_at, next_attempt_at, "
            "status, verified_at, exact_current_cents, snapshot_json) "
            "VALUES (?, ?, ?, ?, 'verified_no_reference', ?, 297, ?)",
            (ITEM_ID, now, now, now, now, _candidate_snapshot(candidate)),
        )
        await conn.commit()
        bot = SimpleNamespace(db=db, get_user=lambda user_id: user, fetch_user=None)

        first = await extreme.fanout_recent_extreme_walmart_prices(bot)
        second = await extreme.fanout_recent_extreme_walmart_prices(bot)

        # The everyday-price lead is consumed without a DM, and the
        # cursor advances (a proven-stable price is not retried).
        assert first["dm_sent"] == 0
        assert user.sent == []
        assert first["examined"] == 1
        assert second["examined"] == 0
    finally:
        await conn.close()


# ------------------------------------------------- untrusted-reference gate


def _raised_bed_candidate(**overrides) -> SourceCandidate:
    """Exhibit A (2026-12-11): a first-sighting garden item at $10.49
    against a $74.00 list its own payload marked untrusted."""

    base = dict(
        source_key="walmart_exact_detail_queue",
        retailer="Walmart",
        title="Expert Gardener Wooden Raised Bed with Metal Texas Trellis, 2.6 cu ft",
        product_url="https://www.walmart.com/ip/16873800784",
        direct_product_url="https://www.walmart.com/ip/16873800784",
        current_price=10.49,
        api_current_price=10.49,
        product_id="16873800784",
        product_id_type="sku",
        sku="16873800784",
        selected_offer_id="6A85E30A379F3AC4AE97587D06D341B7",
        seller_name="Walmart.com",
        fulfillment_type="online",
        stock_status="Available",
        can_add_to_cart=True,
        variant_attributes={
            "seller": "Walmart.com",
            "walmartSeller": "yes",
            "exactDetailItemId": "16873800784",
            "exactDetailPriceProof": "yes",
            "referenceContextPrice": "74.00",
            "referenceContextSource": "msrp",
            "referencePriceTrusted": "no",
            "categoryPath": (
                "Home Page/Patio & Garden/Garden Center/"
                "Raised Garden Beds"
            ),
            "availableOnline": "true",
        },
    )
    base.update(overrides)
    return SourceCandidate(**base)


def test_untrusted_reference_blocks_exhibit_a_shape() -> None:
    # Fresh item, extreme ratio, trusted seller — but the payload
    # itself marks the $74 list untrusted, so no lead may fire.
    assert underprice_lead_reference(_raised_bed_candidate()) is None
    assert build_underprice_lead_card(_raised_bed_candidate()) is None


def test_trusted_reference_same_shape_fires() -> None:
    candidate = _with_attrs(
        _raised_bed_candidate(), referencePriceTrusted="yes"
    )
    assert underprice_lead_reference(candidate) == 74.00


def test_absent_trust_flag_does_not_block() -> None:
    candidate = _raised_bed_candidate()
    attrs = dict(candidate.variant_attributes)
    del attrs["referencePriceTrusted"]
    candidate.variant_attributes = attrs
    assert underprice_lead_reference(candidate) == 74.00


def test_untrusted_reference_flag_forms() -> None:
    for negative in ("no", "No", "false", "0", False):
        candidate = _with_attrs(
            _bf2042_candidate(), referencePriceTrusted=negative
        )
        assert underprice_lead_reference(candidate) is None, negative
    for positive in ("yes", "true", "1"):
        candidate = _with_attrs(
            _bf2042_candidate(), referencePriceTrusted=positive
        )
        assert underprice_lead_reference(candidate) == 69.99, positive
