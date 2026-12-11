from __future__ import annotations

"""Source-informed Walmart bargain triage without a closed SKU/model whitelist.

This is *not* proof of a markdown: it only decides which unusually cheap items
merit timely exact-offer verification and opt-in lead delivery. Proof and seller
checks remain at the authoritative exact-detail/posting boundary.
"""

import re
from typing import Any

# Product value must not be inferred from a case or replacement part bearing
# the name of an expensive device. Apply these exclusions before any positive
# Walmart category, product type, or trusted reference signal.
ACCESSORY = re.compile(
    r"\b(?:case|cover|protector|charger|cable|adapter|replacement|parts? only"
    r"|box only|mount|holder|remote control|display dummy|sticker|decal|"
    r"drill bits?|driver bits?|saw blades?|bit sets?|"
    r"screen protector|refill|repair part|protective sleeve|"
    r"bags?|filters?|hoses?|belts?|brush\s*heads?|attachments?|nozzles?)\b",
    re.IGNORECASE,
)


def is_accessory_title(title: str) -> bool:
    """True when a title describes an accessory/part, not a primary product.

    A listing that names a primary product and mentions an accessory only as
    an included item ("TV with remote control", "laptop with charger
    included") is a bundle, not an accessory: the accessory words sit in a
    trailing "with ..." clause and the text before that clause is not itself
    an accessory. An accessory sold on its own ("Remote Control for Samsung
    TV", "DeWalt 20V drill bit set") has no such clause and stays rejected.
    A blank title counts as an accessory so callers can use this directly.
    """
    if not title or not title.strip():
        return True
    if ACCESSORY.search(title) is None:
        return False
    with_match = re.search(r"\bwith\b", title, re.IGNORECASE)
    if with_match is None:
        return True
    prefix = title[: with_match.start()].strip()
    suffix = title[with_match.start():]
    if (
        prefix
        and ACCESSORY.search(prefix) is None
        and ACCESSORY.search(suffix) is not None
    ):
        return False
    return True

# Walmart categoryPath is a retailer-origin product taxonomy, not a model-name
# allowlist. That permits new brands and product generations automatically.
VALUABLE_DEPARTMENTS = (
    "electronics", "computers", "tablet", "cell phones", "video games",
    "televisions", "home theater", "appliances", "furniture", "power tools",
    "jewelry", "cameras", "sporting goods", "fitness equipment",
    "smart home", "audio equipment",
)
ACCESSORY_DEPARTMENTS = (
    "accessories", "cases", "chargers", "cables", "replacement parts",
    "screen protectors", "mounts", "components",
)
# General product nouns allow new brands and models without curated SKU names.
DURABLE_PRODUCT_TYPE = re.compile(
    r"\b(?:tablet|smartphone|cell\s*phone|mobile\s*phone|laptop|notebook|"
    r"desktop\s*(?:computer|pc)|computer|television|oled\s*tv|qled\s*tv|"
    r"monitor|gaming\s*console|game\s*console|handheld\s*console|"
    r"graphics\s*card|gpu|camera|projector|drone|robot\s*vacuum|vacuums?|"
    r"refrigerator|dishwasher|washing\s*machine|dryer|power\s*tool|"
    r"electric\s*bike|treadmill|smartwatch|headphones|earbuds|"
    r"coffee\s*maker|espresso\s*(?:machine|maker)|mixer|"
    r"headset|processor|cpu|ram|memory|"
    r"ssd|solid\s*state\s*drive|nvme|storage|"
    r"printer|office\s*chair|mattress|"
    r"controllers?|gamepads?|joy[-\s]?cons?)\b",
    re.IGNORECASE,
)
# Compatibility fallback for earlier exact snapshots lacking source category;
# no fixed model numbers, and new category/type matches do not need this.
DEVICE_FAMILY = re.compile(
    r"\b(?:galaxy\s+(?:tab|s\d+|z\s*(?:fold|flip)|a\d+)|"
    r"iphone|ipad|pixel\s*\d+|macbook|playstation\s*\d+|"
    r"xbox\s+series|nintendo\s+switch|meta\s*quest|oculus\s*quest)\b",
    re.IGNORECASE,
)


def primary_product_evidence(candidate: Any, *, trusted_reference: float | None = None) -> str | None:
    """Return why a low-priced item may be substantial, or None for weak signals.

    This does not claim an MSRP or independently establish retail value. For
    unrecognized products with no retailer category or trustworthy baseline,
    keep the offer private rather than guessing a public windfall.
    """
    if candidate is None:
        return None
    title = " ".join(
        str(value or "") for value in (
            getattr(candidate, "title", ""),
            getattr(candidate, "parent_title", ""),
        )
    ).strip()
    if not title or is_accessory_title(title):
        return None
    attrs = getattr(candidate, "variant_attributes", None) or {}
    category = str(attrs.get("category") or attrs.get("categoryPath") or "").lower()
    # A parent such as "Cell Phones & Accessories" may contain the real
    # "Cell Phones" product leaf. Reject accessory *leaves*, not the entire
    # ancestry, or we silently discard new phone brands again.
    category_leaf = re.split(r"[/|>]", category)[-1].strip()
    if category and any(dept in category for dept in VALUABLE_DEPARTMENTS):
        if not any(bad in category_leaf for bad in ACCESSORY_DEPARTMENTS):
            return "walmart_category"
    if DURABLE_PRODUCT_TYPE.search(title):
        return "product_type"
    if DEVICE_FAMILY.search(title):
        return "device_family"
    if trusted_reference is not None:
        try:
            if float(trusted_reference) >= 50:
                return "trusted_reference"
        except (TypeError, ValueError, OverflowError):
            pass
    return None


# Price errors are relative, not absolute: a $600 TV at $49 is a glitch even
# though it is far above $10. A price at or below this fraction of a trusted
# reference counts as a price-error-level anomaly at any price point.
PRICE_ERROR_MAX_RATIO = 0.20
PRICE_ERROR_MIN_REFERENCE = 50.0
ABSOLUTE_EXTREME_MAX_PRICE = 10.0


def is_price_error_ratio(
    current_price: Any, reference_price: Any
) -> bool:
    """True when price is <= PRICE_ERROR_MAX_RATIO of a substantial reference."""
    try:
        price = float(current_price)
        reference = float(reference_price)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        price > 0
        and reference >= PRICE_ERROR_MIN_REFERENCE
        and price <= reference * PRICE_ERROR_MAX_RATIO
    )


def is_trusted_price_error(
    candidate: Any, *, current_price: Any, trusted_reference: Any
) -> bool:
    """Ratio anomaly backed by an exact-detail validated reference price."""
    attrs = getattr(candidate, "variant_attributes", None) or {}
    trusted_flag = str(attrs.get("referencePriceTrusted") or "").strip().lower()
    return trusted_flag in {"yes", "true", "1"} and is_price_error_ratio(
        current_price, trusted_reference
    )


def is_priority_extreme_discovery(
    candidate: Any, *, current_price: float | None, trusted_reference: float | None
) -> bool:
    """Boost potentially valuable extreme leads in the shared queue.

    Boost a recognized primary product at <=$10 or a non-accessory item at
    <=20% of a substantial *trusted* reference. A merchant's display-only
    MSRP is not independent value proof and must not get price-error priority.
    A search result is only a discovery observation; exact detail still checks
    identity, seller, stock and price.
    """
    try:
        price = float(current_price) if current_price is not None else None
    except (TypeError, ValueError, OverflowError):
        return False
    if price is None or price <= 0:
        return False
    if price <= ABSOLUTE_EXTREME_MAX_PRICE and primary_product_evidence(
        candidate, trusted_reference=trusted_reference
    ) is not None:
        return True
    title = " ".join(
        str(getattr(candidate, key, "") or "") for key in ("title", "parent_title")
    )
    if is_accessory_title(title):
        return False
    return is_price_error_ratio(price, trusted_reference)


# ---------------------------------------------------------------------------
# Walmart-listed (MSRP / list) price anomalies
#
# Walmart's Affiliate API returns ``msrp`` for most items, but SniperPlug never
# trusts it as markdown proof (inflated MSRPs are common). That policy is right
# for "% OFF" posts, yet it left a blind spot: an exact-verified $49 offer on an
# item Walmart itself lists at $599 had *no* delivery lane at all, because it is
# neither a verified markdown nor a sub-$10 product-type lead. The listed price
# is source data, not an invented MSRP, so it can support an opt-in exact-price
# lead when the anomaly is extreme (<=20% of list) and the offer is either sold
# by Walmart itself or is recognizably substantial hardware. No percentage is
# claimed; the alert states both numbers and that the list price is unverified.
# ---------------------------------------------------------------------------
LISTED_REFERENCE_KEYS = (
    "msrp",
    "referenceContextPrice",
    "listPrice",
    "walmartListedReferencePrice",
)
# Walmart's API returns $99.99 as the list/MSRP for items that have no
# real list price at all — a fallback value, not merchandising data.
# Observed live 2026-11-23 on unrelated cheap goods whose product pages
# show no was-price at all: Pen+Gear ballpoint pens at their everyday
# $2.94 (item 428327170), Equate antacid at $4.94, a pet waterer at
# $6.48, cookie mix at $2.97 — all carrying the identical "list" of
# $99.99. A $99.99 list therefore proves nothing about value and must
# never be the sole evidence for an underprice / listed-anomaly lead.
# Genuinely-$99.99 items are unaffected in the lanes that matter: they
# still qualify through trusted was-price references and observed
# price drops, which never read this function.
PLACEHOLDER_LIST_PRICES = frozenset({99.99})
# Low-ticket office / school supplies: consumable stationery whose
# Walmart list prices are routinely fictional relative to a $1–$15
# everyday price. Matched against title and categoryPath. These goods
# remain eligible through observed-price-drop and verified-markdown
# lanes, which use real evidence.
LOW_TICKET_SUPPLIES = re.compile(
    r"\b(?:office\s+supplies|school\s+supplies|stationery|"
    r"writing\s+(?:instruments?|utensils?)|ballpoint|"
    r"pens?|pencils?|markers?|highlighters?|crayons?|"
    r"glue\s+sticks?|erasers?|staplers?|staples)\b",
    re.IGNORECASE,
)
# Gift cards and prepaid credit: a gift card's "price" is a denomination
# the buyer picks from a menu, not a merchandising price, and Walmart
# returns a large denomination as the list/MSRP — a $5 option against a
# "$500.01 list" is the menu, not a price error. Observed live
# 2026-11-23: three Walmart gift cards at $5.00 against lists of $50.00
# and $500.01 in the underprice lane's saved fire set. Matched against
# title and categoryPath. Real gift-card markdowns remain reachable
# through the verified-markdown and observed-price-drop lanes.
GIFT_CARD_GOODS = re.compile(
    r"\b(?:gift\s*cards?|e-?gift\s*cards?|prepaid\s+(?:cards?|credit))\b",
    re.IGNORECASE,
)
# Food and grocery: staple foods sell at $0.50–$16 every day, and
# Walmart's returned list for them is routinely absurd — observed live
# 2026-11-23 in the underprice lane's saved fire set: taco seasoning at
# $0.48 against a $1,149.99 "list", Campbell's soup at $1.96 against
# $402.99, a frozen pot pie at $1.00 against $77.11. The title pattern
# covers staple product types (including pet food, whose categoryPath
# sits under Pets, not Food); the category pattern is anchored to whole
# path segments so a food *processor* (a kitchen appliance under
# Kitchen & Dining) is not mistaken for food. These goods remain
# eligible through the observed-price-drop and verified-markdown lanes.
FOOD_GROCERY_GOODS = re.compile(
    r"\b(?:(?:dog|cat|pet)\s*food|soups?|seasoning(?:\s*mix)?|macaroni|"
    r"pot\s*pie|frozen\s*(?:meals?|dinners?|entrees?|pizza))\b",
    re.IGNORECASE,
)
FOOD_GROCERY_CATEGORY = re.compile(
    r"(?:^|/)\s*(?:food|grocery|groceries|pantry)\s*(?:/|$)",
    re.IGNORECASE,
)
# Consumables as a class — food, grocery, cleaning, health consumables and
# baby formula — are never high-value resale/keep products, and Walmart's
# list prices for them are routinely fictional. Observed live 2026-12-11:
# an Enfamil A.R. baby formula tub (SKU 15747425) at its everyday $45.97
# posted publicly as an "Extreme exact-price find" because a $249.99
# returned list price cleared the anomaly ratio and no screen covered
# formula (its categoryPath sits under Baby, not Food). The public
# extreme lane therefore rejects the whole consumable class on title AND
# category, on exact price and on listed-price anomaly alike. A genuine
# verified markdown on these goods is unaffected: that lane uses a
# verified was-price, not an exact price or a list price.
PUBLIC_CONSUMABLE_GOODS = re.compile(
    r"\b(?:baby\s*formula|infant\s*formula|formula\s*(?:powder|milk)|"
    r"baby\s*food|baby\s*cereal)\b",
    re.IGNORECASE,
)
PUBLIC_CONSUMABLE_CATEGORY = re.compile(
    r"(?:^|/)\s*(?:baby\s*formula|formula\s*feeding|baby\s*food|"
    r"household\s*essentials)\s*(?:/|$)",
    re.IGNORECASE,
)


def is_public_consumable(candidate: Any) -> bool:
    """True when the item is a consumable the public extreme lane must
    never post on exact-price or listed-price evidence alone."""
    if candidate is None:
        return False
    title = " ".join(
        str(getattr(candidate, key, "") or "")
        for key in ("title", "parent_title")
    ).strip()
    attrs = getattr(candidate, "variant_attributes", None) or {}
    category = str(attrs.get("categoryPath") or attrs.get("category") or "")
    return bool(
        PUBLIC_CONSUMABLE_GOODS.search(title)
        or PUBLIC_CONSUMABLE_CATEGORY.search(category)
        or CHEAP_CONSUMABLE.search(title)
        or FOOD_GROCERY_GOODS.search(title)
        or FOOD_GROCERY_CATEGORY.search(category)
        or CLEANING_CHEMICAL_GOODS.search(title)
        or CLEANING_CHEMICAL_GOODS.search(category)
        or HEALTH_CONSUMABLE_GOODS.search(title)
        or HEALTH_CONSUMABLE_CATEGORY.search(category)
    )
# Cleaning and household chemicals: bleach, drain openers and bulk
# cleaners carry the same fictional-list pattern — observed live
# 2026-11-23: four Clorox bleach listings at $3.98–$6.26 against lists
# of $51.46–$113.99, Drano at $9.47 against $108.21. Matched against
# title and categoryPath (the Household Essentials department is
# consumables by construction). "Vacuum cleaner" style appliances are
# deliberately not matched: no bare "cleaner" term. Real markdowns on
# these goods remain reachable through the real-evidence lanes.
CLEANING_CHEMICAL_GOODS = re.compile(
    r"\b(?:bleach|drain\s*(?:clean\w*|clog|opener)|cleaning\s*supplies|"
    r"household\s*essentials|all[-\s]*purpose\s*cleaner|degreaser|"
    r"disinfect\w*)\b",
    re.IGNORECASE,
)
# Electronics accessories: the shared ACCESSORY pattern (applied to
# titles via is_accessory_title) already covers cases, chargers,
# cables, mounts and parts, but the durable-type lists deliberately
# treat headsets, headphones and earbuds as primary products — so a
# headset against an inflated list walked straight past every screen
# in the list-price-only lanes. Observed live 2026-11-23: a Logitech
# H390 headset at its everyday $29.56 against a $240 "list". In the
# list-price-only lanes that exemption ends. Titles are screened with
# the same trailing-"with" bundle guard as is_accessory_title, so a
# console sold *with* a headset is still a console; categories are
# screened on the leaf only, because an accessory ancestry ("Cell
# Phones & Accessories") must not condemn the phones filed under it —
# the leaf is what names the product. Primary hardware (consoles,
# phones, laptops, TVs) is untouched, and accessories remain
# reachable through the verified-markdown and price-drop lanes.
ELECTRONICS_ACCESSORY_GOODS = re.compile(
    r"\b(?:headsets?|headphones?|earbuds?|earphones?|microphones?|"
    r"(?:phone|tablet|laptop|carrying|protective)\s*cases?|"
    r"charging\s*(?:docks?|stations?|stands?|pads?))\b",
    re.IGNORECASE,
)
ELECTRONICS_ACCESSORY_CATEGORY_LEAF = re.compile(
    r"\b(?:accessories|headsets?|headphones?|earbuds?|earphones?|"
    r"microphones?|cases?|chargers?|cables?|mounts?|"
    r"screen\s*protectors?)\b",
    re.IGNORECASE,
)


def is_electronics_accessory_title(title: str) -> bool:
    """True when a title names an electronics accessory as the product.

    Mirrors is_accessory_title's bundle rule: an accessory named only
    in a trailing "with ..." clause is an included extra, not the
    product itself.
    """
    if not title or not title.strip():
        return False
    if ELECTRONICS_ACCESSORY_GOODS.search(title) is None:
        return False
    with_match = re.search(r"\bwith\b", title, re.IGNORECASE)
    if with_match is None:
        return True
    prefix = title[: with_match.start()].strip()
    suffix = title[with_match.start():]
    if (
        prefix
        and ELECTRONICS_ACCESSORY_GOODS.search(prefix) is None
        and ELECTRONICS_ACCESSORY_GOODS.search(suffix) is not None
    ):
        return False
    return True


def is_electronics_accessory_category(category: str) -> bool:
    """True when the category *leaf* names an electronics accessory."""
    if not category or not str(category).strip():
        return False
    leaf = re.split(r"[/|>]", str(category))[-1].strip()
    return ELECTRONICS_ACCESSORY_CATEGORY_LEAF.search(leaf) is not None


# Audio-headset class only (round 4, 2026-11-23): headsets, headphones,
# earbuds and earphones as the product itself. Deliberately narrower
# than ELECTRONICS_ACCESSORY_GOODS — Felix named the headset class for
# the public listed-price lane, not accessories in general. Two guards
# keep primary hardware safe: the trailing-"with" bundle rule (a
# console sold *with* a headset is still a console), and the VR
# exception (a VR headset — Meta Quest, PlayStation VR — is a primary
# device whose name happens to contain "headset"; it stays eligible
# through the device-family hardware evidence, exactly as before).
AUDIO_HEADSET_TERMS = re.compile(
    r"\b(?:headsets?|headphones?|earbuds?|earphones?)\b",
    re.IGNORECASE,
)
AUDIO_HEADSET_CATEGORY_LEAF = re.compile(
    r"\b(?:headsets?|headphones?|earbuds?|earphones?)\b",
    re.IGNORECASE,
)
VR_HEADSET_TITLE = re.compile(
    r"\b(?:vr\s*\d+|vr\s+headsets?|virtual\s*reality|meta\s*quest|oculus|psvr)\b",
    re.IGNORECASE,
)


def is_audio_headset_title(title: str) -> bool:
    """True when a title names an audio headset-class product itself."""
    if not title or not title.strip():
        return False
    if VR_HEADSET_TITLE.search(title):
        return False
    if AUDIO_HEADSET_TERMS.search(title) is None:
        return False
    with_match = re.search(r"\bwith\b", title, re.IGNORECASE)
    if with_match is None:
        return True
    prefix = title[: with_match.start()].strip()
    suffix = title[with_match.start():]
    if (
        prefix
        and AUDIO_HEADSET_TERMS.search(prefix) is None
        and AUDIO_HEADSET_TERMS.search(suffix) is not None
    ):
        return False
    return True


def is_audio_headset_category(category: str) -> bool:
    """True when the category *leaf* names an audio headset class."""
    if not category or not str(category).strip():
        return False
    leaf = re.split(r"[/|>]", str(category))[-1].strip()
    return AUDIO_HEADSET_CATEGORY_LEAF.search(leaf) is not None


# Health and personal-care consumables: ointments, eye care, first
# aid and medicated consumables carry the same fictional-list pattern
# as food and cleaning chemicals — observed live 2026-11-23: GenTeal
# eye ointment at $11.26 against a $1,149.99 "list". Vitamins and
# supplements are already screened by CHEAP_CONSUMABLE below; this
# screen covers the rest of the consumable health shelf, on title and
# on the consumable-specific category segments (durable medical
# devices such as blood-pressure monitors sit under different
# segments and are not matched). Real markdowns on these goods remain
# reachable through the verified-markdown and price-drop lanes.
HEALTH_CONSUMABLE_GOODS = re.compile(
    r"\b(?:ointments?|eye\s*drops?|dry\s*eye|nasal\s*spray|"
    r"cough\s*drops?|lozenges?|bandages?|antiseptic|hydrocortisone|"
    r"anti[-\s]*itch|antifungal|saline\s*(?:solution|spray)|"
    r"contact\s*lens\s*(?:solution|cleaner)|first[-\s]*aid|"
    r"medicated\s*(?:pads?|wipes?|cream|ointment|shampoo))\b",
    re.IGNORECASE,
)
HEALTH_CONSUMABLE_CATEGORY = re.compile(
    r"\b(?:eye\s*care|vitamins?|dietary\s*supplements?|first\s*aid|"
    r"pain\s*relief|cold\s*(?:and|&)\s*flu|digestive\s*health|"
    r"personal\s*care|feminine\s*care|incontinence)\b",
    re.IGNORECASE,
)
CHEAP_CONSUMABLE = re.compile(
    r"\b(?:detergent|soap|paper\s*towels?|toilet\s*paper|tissue|wipes|diapers?|"
    r"snacks?|candy|soda|bottled\s*water|shampoo|conditioner|toothpaste|"
    r"vitamins?|supplements?)\b",
    re.IGNORECASE,
)
# Departments where Walmart's MSRP/"list" price is routinely fictional, so a
# low price against it is ordinary merchandising, not a price error. Matched in
# the title or the categoryPath. These goods remain eligible through the
# observed-price-drop and verified-markdown lanes, which use real evidence.
MSRP_INFLATED_GOODS = re.compile(
    r"\b(?:jewel(?:ry|lery)|earrings?|necklaces?|bracelets?|pendants?|"
    r"(?:engagement|wedding|promise|diamond|gold|silver|fashion|cocktail)\s+rings?|"
    r"anklets?|charms?|cubic\s*zirconia|sterling\s*silver|"
    r"cloth(?:ing|es)|apparel|shirts?|t-?shirts?|tees?|tops?|blouses?|hoodies?|"
    r"sweat(?:shirt|er)s?|jackets?|coats?|dress(?:es)?|skirts?|jeans|pants|"
    r"shorts|leggings|pajamas?|underwear|socks|bras?|swimsuits?|uniforms?|"
    r"shoes?|sneakers?|boots?|sandals?|slippers?|handbags?|purses?|wallets?|"
    r"backpacks?|hats?|caps?|scarf|scarves|gloves|"
    r"beauty|cosmetics?|makeup|fragrances?|perfumes?|parfum|cologne|"
    r"eau\s+de|lotions?|skin\s*care|nail\s*polish|wigs?|hair\s*extensions?|"
    r"rugs?|curtains?|drapes?|comforters?|bedding|sheet\s*sets?|pillows?|"
    r"blankets?|throws?|towels?|bath\s*mats?|wall\s*art|home\s*d[eé]cor|"
    r"artificial\s*(?:flowers?|plants?)|candles?|"
    r"dinnerware|drinkware|flatware|mugs?|tumblers?|"
    r"costumes?|party\s*supplies|seasonal|holiday\s*d[eé]cor|"
    r"arts?\s*(?:&|and)?\s*crafts?|craft\s*supplies|fabric)\b",
    re.IGNORECASE,
)
# Non-hardware Walmart-sold goods must clear a much higher bar than hardware.
LISTED_ANOMALY_MIN_REFERENCE = 100.0
LISTED_ANOMALY_MIN_SAVINGS = 75.0
WALMART_FIRST_PARTY_SELLERS = {
    "walmart", "walmart.com", "walmart stores inc", "walmart stores, inc.",
}


def _positive_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        parsed = float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


def walmart_listed_reference(candidate: Any) -> float | None:
    """Return the list/MSRP price Walmart's own API returned for this item."""

    attrs = getattr(candidate, "variant_attributes", None) or {}
    for key in LISTED_REFERENCE_KEYS:
        value = _positive_float(attrs.get(key))
        if value is not None and value not in PLACEHOLDER_LIST_PRICES:
            return value
    return None


def is_walmart_first_party(candidate: Any) -> bool:
    attrs = getattr(candidate, "variant_attributes", None) or {}
    if str(attrs.get("walmartSeller") or "").strip().lower() == "yes":
        return True
    seller = " ".join(
        str(getattr(candidate, "seller_name", None) or attrs.get("seller") or "").lower().split()
    )
    return seller in WALMART_FIRST_PARTY_SELLERS


def listed_price_anomaly(
    candidate: Any, *, current_price: Any = None
) -> float | None:
    """Return Walmart's listed price when the exact price is an extreme anomaly.

    Requirements, all fail-closed:
    * current exact price is <= 20% of a Walmart-returned list price >= $50;
    * not an accessory/part, not digital credit/software/subscription, not a
      cheap consumable;
    * not an electronics accessory (round 4, 2026-11-23): the hardware
      branch below must not rescue a headset-class item on a list price
      alone — the H390 at its everyday $29.56 against a $240 "list" was
      the deliberate headset lead Felix ordered reversed. Headsets with
      verified evidence (trusted was-price, observed drop) use other
      lanes and are unaffected;
    * either recognizably substantial hardware (any seller), or sold by
      Walmart itself with a list price >= $100, savings >= $75, and not in a
      department where MSRP inflation is endemic (apparel, jewelry, shoes,
      beauty, decor/textiles, tableware). Inflated MSRPs on ordinary goods
      therefore cannot qualify.

    ``current_price`` overrides the candidate's API price: the page-price
    lane passes the verified page-observed price, so a page-only glitch
    against a Walmart list price can qualify the same way an API-priced
    row does. The list price itself always comes from the candidate's
    snapshot (the API's msrp/list fields, copied into the proof
    attributes regardless of whether a current price exists), never from
    the page. No list price in the snapshot means no anomaly.
    """

    if candidate is None:
        return None
    if current_price is None:
        current_price = getattr(candidate, "api_current_price", None)
    current = _positive_float(current_price)
    listed = walmart_listed_reference(candidate)
    if current is None or listed is None or not is_price_error_ratio(current, listed):
        return None
    title = " ".join(
        str(getattr(candidate, key, "") or "") for key in ("title", "parent_title")
    ).strip()
    attrs = getattr(candidate, "variant_attributes", None) or {}
    source_type = " ".join(
        str(attrs.get(k) or "") for k in ("productType", "product_type")
    )
    fulfillment = str(getattr(candidate, "fulfillment_type", "") or "")
    category = str(attrs.get("categoryPath") or attrs.get("category") or "")
    if (
        not title
        or is_accessory_title(title)
        or is_public_consumable(candidate)
        or NON_HARDWARE_PUBLIC_LEADS.search(" ".join((title, source_type, fulfillment)))
        or CHEAP_CONSUMABLE.search(title)
        # Round 4: screen the audio-headset class BEFORE the hardware
        # branch, so "headset" in PUBLIC_HIGH_VALUE_HARDWARE can no
        # longer rescue an inflated list price. The predicate is
        # headset-only by design (see is_audio_headset_title): the
        # wider electronics-accessory class already fails this function
        # elsewhere, and a VR headset is a primary device, not an audio
        # accessory.
        or is_audio_headset_title(title)
        or is_audio_headset_category(category)
        or AUDIO_HEADSET_TERMS.search(source_type)
    ):
        return None
    # Substantial hardware (TVs, consoles, laptops, power tools...) at <=20% of
    # its listed price is a likely price error from any seller.
    if public_extreme_value_evidence(candidate) == "high_value_hardware":
        return listed
    # Everything else needs Walmart itself as seller, a substantial list price
    # and absolute savings, and must not be a department where MSRP inflation
    # is endemic (apparel, jewelry, shoes, beauty, decor/textiles, tableware).
    if (
        is_walmart_first_party(candidate)
        and listed >= LISTED_ANOMALY_MIN_REFERENCE
        and listed - current >= LISTED_ANOMALY_MIN_SAVINGS
        and MSRP_INFLATED_GOODS.search(title) is None
        and MSRP_INFLATED_GOODS.search(category) is None
        and LOW_TICKET_SUPPLIES.search(title) is None
        and LOW_TICKET_SUPPLIES.search(category) is None
        and GIFT_CARD_GOODS.search(title) is None
        and GIFT_CARD_GOODS.search(category) is None
        and FOOD_GROCERY_GOODS.search(title) is None
        and FOOD_GROCERY_CATEGORY.search(category) is None
        and CLEANING_CHEMICAL_GOODS.search(title) is None
        and CLEANING_CHEMICAL_GOODS.search(category) is None
        and not is_electronics_accessory_title(title)
        and not is_electronics_accessory_category(category)
        and HEALTH_CONSUMABLE_GOODS.search(title) is None
        and HEALTH_CONSUMABLE_CATEGORY.search(category) is None
    ):
        return listed
    return None


# ---------------------------------------------------------------------------
# Sibling-offer gap leads
#
# A third-party offer can hide behind a normal main-offer price: the
# owner's Galaxy Tab S9 Wi-Fi was bought for $330 as a Like New sibling
# offer while the item's main offer sat at its normal price. Neither
# existing lead gate sees that shape — the sibling is far above $10 and
# nowhere near 20% of the list price — because both compare the price
# only against the item's own list. The gap gate compares it against
# the *main offer's* price instead, with the same conservatism: the
# main offer must be substantial (>= $50), the sibling must sit at or
# below 60% of it with at least $75 of absolute gap (the listed-anomaly
# savings floor), the product must be independently substantial, and
# the condition must be New, Like New, or Open Box — a damaged or
# for-parts offer never qualifies, and neither does an accessory or a
# consumable. The evidence is a gap, not a markdown: the lead states
# both prices and claims no discount.
# ---------------------------------------------------------------------------
SIBLING_GAP_MAX_RATIO = 0.60
SIBLING_GAP_MIN_MAIN_PRICE = 50.0
SIBLING_GAP_MIN_SAVINGS = 75.0
SIBLING_GAP_CONDITIONS = {"", "new", "like new", "open box", "open-box"}


def sibling_condition(candidate: Any) -> str:
    """The offer's own condition text, normalized for comparison."""
    raw = str(getattr(candidate, "condition", None) or "").strip()
    if not raw:
        attrs = getattr(candidate, "variant_attributes", None) or {}
        raw = str(attrs.get("selectedOfferCondition") or "").strip()
    return " ".join(raw.lower().split())


def sibling_gap_lead_evidence(candidate: Any) -> tuple[float, float] | None:
    """Return (sibling price, main offer price) when a sibling offer is
    a gap lead, else None. See the lane comment above."""
    if candidate is None:
        return None
    attrs = getattr(candidate, "variant_attributes", None) or {}
    if str(attrs.get("siblingOfferProof") or "").strip().lower() != "yes":
        return None
    if sibling_condition(candidate) not in SIBLING_GAP_CONDITIONS:
        return None
    if is_public_consumable(candidate):
        return None
    title = " ".join(
        str(getattr(candidate, key, "") or "")
        for key in ("title", "parent_title")
    ).strip()
    if not title or is_accessory_title(title):
        return None
    if public_extreme_value_evidence(candidate, trusted_reference=None) is None:
        return None
    price = _positive_float(
        getattr(candidate, "api_current_price", None)
        or getattr(candidate, "current_price", None)
    )
    main = _positive_float(attrs.get("siblingOfferMainPrice"))
    if price is None or main is None:
        return None
    if main < SIBLING_GAP_MIN_MAIN_PRICE:
        return None
    if price > main * SIBLING_GAP_MAX_RATIO:
        return None
    if main - price < SIBLING_GAP_MIN_SAVINGS:
        return None
    return price, main


def exact_price_lead_evidence(
    candidate: Any, *, trusted_reference: float | None = None
) -> str | None:
    """Single authority for whether an exact offer is an alertable price lead.

    Returns ``"high_value_hardware"`` only for <=$10 substantial hardware,
    or None. Walmart list/MSRP alone never qualifies an offer for public
    extreme-price delivery. Verified markdowns belong to the separate
    threshold-based markdown lane.
    """

    if candidate is None:
        return None
    current = _positive_float(getattr(candidate, "api_current_price", None))
    if current is None or current > ABSOLUTE_EXTREME_MAX_PRICE:
        return None
    if is_public_consumable(candidate):
        return None
    if primary_product_evidence(candidate, trusted_reference=trusted_reference) is None:
        return None
    if public_extreme_value_evidence(candidate, trusted_reference=trusted_reference) is None:
        return None
    return "high_value_hardware"


# Discovery deliberately stays broad, but a public "extreme" alert needs stronger
# value evidence than a $10 item belonging to Electronics, Jewelry or Video Games.
# These are product *types*, not an allowlist of brands or model/SKU numbers.
PUBLIC_HIGH_VALUE_HARDWARE = re.compile(
    r"\b(?:tablet(?:\s+computer)?|smartphone|cell\s*phone|mobile\s*phone|"
    r"laptop|notebook\s*(?:computer|pc)|desktop\s*(?:computer|pc)|"
    r"all[-\s]?in[-\s]?one\s*(?:computer|pc)|television|oled\s*tv|qled\s*tv|"
    r"monitor|(?:video\s*game\s*|game\s*|gaming\s*|handheld\s*)?consoles?|"
    r"controllers?|gamepads?|joy[-\s]?cons?|graphics\s*card|gpu|projector|drone|"
    r"robot\s*vacuum|vacuums?|refrigerator|"
    r"dishwasher|washing\s*machine|tumble\s*dryer|power\s*tool|"
    r"electric\s*bike|treadmill|(?:cordless|power|hammer)\s*drill|"
    r"drill\s*driver|impact\s*driver|"
    r"headset|processor|cpu|ram|memory|"
    r"ssd|solid\s*state\s*drive|nvme|storage|"
    r"espresso\s*(?:machine|maker)|mixer)\b",
    re.IGNORECASE,
)
PUBLIC_HIGH_VALUE_CATEGORY_LEAF = re.compile(
    r"^(?:tablets?|tablet\s*computers?|cell\s*phones?|smartphones?|"
    r"mobile\s*phones?|laptops?|laptop\s*computers?|notebooks?|"
    r"desktop\s*(?:computers?|pcs?)|computer\s*monitors?|monitors?|"
    r"televisions?|tvs?|consoles?|game\s*consoles?|gaming\s*consoles?|"
    r"video\s*game\s*consoles?|game\s*controllers?|gaming\s*controllers?|"
    r"gamepads?|joy[-\s]?cons?|graphics\s*cards?|projectors?|"
    r"robot\s*vacuums?|vacuums?|vacuum\s*cleaners?|refrigerators?|dishwashers?|washing\s*machines?|"
    r"treadmills?|electric\s*bikes?|headsets?|processors?|cpus?|memory|"
    r"ssds?|solid\s*state\s*drives?|espresso\s*machines?|mixers?)$",
    re.IGNORECASE,
)
# Product-family names in software and accessories do not make those items
# consoles. These exclusions apply to title, parent title and source type.
NON_HARDWARE_PUBLIC_LEADS = re.compile(
    r"\b(?:gift\s*cards?|gift\s*certificates?|e[-\s]?gift|"
    r"v\s*g\s*c|subscriptions?|memberships?|prepaid|"
    r"digital\s*(?:code|credit|delivery|download|game|gift|item)|"
    r"download\s*code|code[-\s]?in[-\s]?box|game\s*code|"
    r"in[-\s]?game\s*(?:currency|credit|coins?|points?)|"
    r"virtual\s*(?:currency|credit|items?)|"
    r"software\s*(?:license|key)|online\s*(?:service|code)|"
    r"(?:video\s*)?games?\s*(?:for|on)\s*(?:nintendo|playstation|xbox)|"
    r"video\s*game(?!\s*(?:console|controller|gamepad))|"
    r"game\s*cartridge|game\s*disc|game\s*software|"
    r"charging\s*(?:dock|stand)|controller\s*(?:stand|grip|skin|shell)|"
    r"(?:thumbstick|joystick)\s*(?:caps?|covers?|grips?))\b",
    re.IGNORECASE,
)

def public_extreme_value_evidence(
    candidate: Any, *, trusted_reference: float | None = None
) -> str | None:
    """Require plausible exceptional value before an exact-priced public post.

    A generic retailer department is not an item-level price anomaly. Unverified
    reference prices must not be used to rescue ordinary $10 goods. Discovery
    may still inspect these items privately using primary_product_evidence.
    """
    if candidate is None:
        return None
    title = " ".join(
        str(value or "") for value in (
            getattr(candidate, "title", ""),
            getattr(candidate, "parent_title", ""),
        )
    ).strip()
    attrs = getattr(candidate, "variant_attributes", None) or {}
    source_type = " ".join(
        str(attrs.get(k) or "") for k in ("productType", "product_type")
    )
    fulfillment = str(getattr(candidate, "fulfillment_type", "") or "")
    if (
        not title
        or is_accessory_title(title)
        or is_public_consumable(candidate)
        or NON_HARDWARE_PUBLIC_LEADS.search(" ".join((title, source_type, fulfillment)))
    ):
        return None

    # Search metadata can be a whole department ("Video Games" or "Jewelry").
    # Only a specific, substantial hardware leaf can establish value.
    category = str(attrs.get("categoryPath") or attrs.get("category") or "").strip()
    leaf = re.split(r"[/|>]", category)[-1].strip()
    if (
        PUBLIC_HIGH_VALUE_HARDWARE.search(title)
        or PUBLIC_HIGH_VALUE_HARDWARE.search(source_type)
        or PUBLIC_HIGH_VALUE_CATEGORY_LEAF.fullmatch(leaf)
    ):
        return "high_value_hardware"

    # Mentions of "Nintendo Switch" or "PlayStation 5" in software titles
    # do not establish that the item is the actual console. Console listings
    # must have an explicit hardware type or precise retailer category.
    console_family = re.search(
        r"\b(?:nintendo\s*switch|playstation\s*\d+|xbox\s+series)\b",
        title,
        re.IGNORECASE,
    )
    if DEVICE_FAMILY.search(title) and console_family is None:
        return "high_value_hardware"

    # Exact-detail validated reference evidence is a separate path for
    # genuinely unusual items outside hardware, without inventing an MSRP.
    if is_trusted_price_error(
        candidate,
        current_price=getattr(candidate, "api_current_price", None),
        trusted_reference=trusted_reference,
    ):
        return "trusted_reference_price_anomaly"
    return None
