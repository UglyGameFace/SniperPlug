"""Owner-approved public value bar for the global catalog autoscan lane.

Public posts from ``global_catalog_autoscan:exact_verified`` were dominated
by $4-$14 grocery/cleaning items and kids clothes. The bar (kids apparel
hard block, consumables out, price >= $25, savings >= $15, and discount
>= 50% or savings >= $40) applies only when a caller opts in with
``public_value_bar=True`` — the public posting boundary. Without the flag
(DM / opt-in ingest path) the same cards pass the quality gate as before.
"""

import discord

from sniperplug.cogs.deal_scanner import DealCard
from sniperplug.services import public_deal_quality as quality

GLOBAL_LABEL = quality.PUBLIC_VALUE_BAR_SOURCE_LABEL


def make_card(title: str, *, current: float, reference: float) -> DealCard:
    discount = (reference - current) / reference * 100 if reference > current else 0.0
    embed = discord.Embed(title=title, description="Exact-verified Walmart deal")
    card = DealCard(
        embed=embed,
        url="https://www.walmart.com/ip/123456",
        label=title,
        score=100,
        discount=discount,
        deal_lane=quality.LANE_VERIFIED_MARKDOWN,
        api_current_price=current,
        api_reference_price=reference,
        api_discount_percent=discount,
        direct_product_url="https://www.walmart.com/ip/123456",
        variant_attributes={"dealLane": quality.LANE_VERIFIED_MARKDOWN},
    )
    card.current_price = current
    return card


def reason(card: DealCard, **kwargs) -> str | None:
    return quality.public_deal_rejection_reason(
        card, source_label=GLOBAL_LABEL, min_discount=1, **kwargs
    )


def test_fitbit_keeps_via_big_savings_clause() -> None:
    card = make_card("Fitbit Versa 4 Fitness Smartwatch", current=119.95, reference=199.95)
    assert reason(card, public_value_bar=True) is None


def test_kids_apparel_hard_blocked_even_at_high_value() -> None:
    card = make_card("Character Toddler Long Sleeve Tee", current=6.0, reference=12.97)
    assert reason(card, public_value_bar=True) == "kids_apparel_not_public"
    rich = make_card("Kids Premium Hoodie Jacket", current=60.0, reference=120.0)
    assert reason(rich, public_value_bar=True) == "kids_apparel_not_public"


def test_kids_toy_is_not_apparel_blocked_by_kids_rule() -> None:
    assert quality.is_kids_apparel_text("KPop Demon Hunters Kids Toy Figure Set") is False
    assert quality.is_kids_apparel_text("Girls Long Sleeve Top") is True
    assert quality.is_kids_apparel_text("Minnie Mouse Toddler Girls Holiday Dress") is True
    assert quality.is_kids_apparel_text("Women's Plus Hoodie") is False


def test_consumables_blocked() -> None:
    clorox = make_card("Clorox Zero Splash Bleach Packs, 24 Count", current=5.27, reference=17.05)
    assert reason(clorox, public_value_bar=True) == "consumable_not_public"
    detergent = make_card("Roma Liquid Laundry Detergent, 88 oz", current=35.0, reference=70.0)
    assert reason(detergent, public_value_bar=True) == "consumable_not_public"


def test_below_bar_legs() -> None:
    popcorn = make_card("Pop Secret Microwave Popcorn, Homestyle", current=4.97, reference=11.0)
    assert (reason(popcorn, public_value_bar=True) or "").startswith("below_public_value_bar:price")
    cheap_savings = make_card("Blue Diamond Ceramic Pan Set", current=26.0, reference=30.0)
    assert (reason(cheap_savings, public_value_bar=True) or "").startswith("below_public_value_bar:savings")
    weak_discount = make_card("Fitbit Versa 4 Fitness Smartwatch", current=90.0, reference=120.0)
    assert (reason(weak_discount, public_value_bar=True) or "").startswith("below_public_value_bar:discount")


def test_one_dollar_premium_tablet_glitch_still_posts() -> None:
    # Standing regression case: a $1 premium tablet against an $899.99
    # was-price is a genuine price error, not a low-value item. The price
    # leg yields only when verified savings reach glitch territory.
    card = make_card('Samsung Galaxy Tab S11 11" 128GB Wi-Fi Tablet', current=1.0, reference=899.99)
    assert reason(card, public_value_bar=True) is None
    small = make_card("Sterling Silver Heart Pendant Necklace", current=9.92, reference=29.99)
    assert (reason(small, public_value_bar=True) or "").startswith("below_public_value_bar:price")


def test_bar_passes_substantial_deal() -> None:
    pan = make_card("Blue Diamond 10-Quart Ceramic Nonstick Pot", current=39.97, reference=129.99)
    assert reason(pan, public_value_bar=True) is None


def test_without_flag_gate_is_unchanged_for_dm_ingest() -> None:
    toddler = make_card("Character Toddler Long Sleeve Tee", current=6.0, reference=12.97)
    assert reason(toddler) is None
    assert quality.is_public_deal_candidate(
        toddler, source_label=GLOBAL_LABEL, min_discount=1
    ) is True
