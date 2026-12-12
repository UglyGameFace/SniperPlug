from __future__ import annotations

from sniperplug.services.jewelry_quality import card_jewelry_rejection_reason

import hashlib
import json
import re
from typing import Any

import discord

from sniperplug.services.deal_threshold_settings import DEFAULT_STARTING_DEAL_PERCENT


PUBLIC_DEAL_LANE_FIELD = "✅ Public deal lane"
PUBLIC_SCOUT_LANE_FIELD = "🧪 Public scout lane"

PUBLIC_SCOUT_LANE_ENABLED_REASON = "Public Scout Lane is enabled for high-confidence review leads"

LANE_VERIFIED_MARKDOWN = "verified_markdown"
LANE_PRICE_MEMORY_DROP = "price_memory_drop"
LANE_OPEN_BOX_LIKE_NEW = "open_box_like_new"
LANE_RESTORED_REFURBISHED = "restored_refurbished"
LANE_USED = "used"
LANE_WALMART_CASH = "walmart_cash"
LANE_CART_PROMO = "cart_promo"
LANE_ONEPAY = "onepay"
LANE_CLEARANCE = "clearance"
LANE_ROLLBACK = "rollback"
LANE_PUBLIC_SCOUT = "public_scout"

GLOBAL_EXACT_OFFER_REFERENCE_SOURCE = "sniperplug.global_exact_offer_memory.stable_price"
GLOBAL_EXACT_OFFER_IDENTITY_PREFIX = "walmart-offer:v1:"
GLOBAL_EXACT_OFFER_IDENTITY_VERSION = "v1"
MIN_GLOBAL_EXACT_OFFER_CONFIRMATIONS = 2

PUBLIC_PRICE_LANES = {
    LANE_VERIFIED_MARKDOWN,
    LANE_PRICE_MEMORY_DROP,
    LANE_OPEN_BOX_LIKE_NEW,
    LANE_RESTORED_REFURBISHED,
    LANE_USED,
}

PRIVATE_PROMO_LANES = {
    LANE_WALMART_CASH,
    LANE_CART_PROMO,
    LANE_ONEPAY,
}

OPEN_BOX_CONDITION_TERMS = ("open box", "open-box", "like new", "like-new", "new other")
RESTORED_CONDITION_TERMS = ("restored", "refurbished", "pre-owned", "pre owned", "preowned", "renewed")
# Plain "Used" is its own condition family: it matched neither term list
# above, so a used offer used to fall through to the plain verified-
# markdown lane with the condition visible only in small print. Word
# boundaries keep "unused" from matching.
USED_CONDITION_PATTERN = re.compile(r"\bused\b")
DISPLAY_REFERENCE_TERMS = ("msrp", "original price", "reference price", "list price")
LOW_TRUST_REFERENCE_TERMS = (
    "ignored reference",
    "ignored suspicious",
    "ignored low-confidence",
    "weak reference",
    "weak/ignored reference",
    "low-trust/suspicious",
    "blocked as low-trust",
    "reference match: blocked",
)
# ---------------------------------------------------------------------------
# Owner-approved public value bar for the global catalog autoscan lane
# (2026-12-12): public posts from that lane were dominated by $4-$14
# grocery/cleaning items and kids clothes verified at ~42%+ off with no
# dollar floor. The bar applies ONLY where a caller opts in with
# ``public_value_bar=True`` (the public posting boundary for
# ``global_catalog_autoscan:exact_verified``). DM / opt-in alert lanes and
# the fanout ingest gate deliberately do not opt in, so members who asked
# for essentials or kids categories keep receiving their DMs.
# ---------------------------------------------------------------------------
PUBLIC_VALUE_BAR_SOURCE_LABEL = "global_catalog_autoscan:exact_verified"
PUBLIC_BAR_MIN_PRICE = 25.0
PUBLIC_BAR_MIN_SAVINGS = 15.0
PUBLIC_BAR_MIN_DISCOUNT = 50.0
PUBLIC_BAR_BIG_SAVINGS = 40.0
# A sub-$25 price survives the price leg only in genuine price-error
# territory: verified savings of $100+ (e.g. a premium tablet at $1
# against an $899.99 was-price — a standing end-to-end regression case).
# Every low-value item behind the owner complaint saved under $15.
PUBLIC_BAR_GLITCH_SAVINGS = 100.0

_KIDS_APPAREL_SUBJECT = re.compile(
    r"\b(?:kids?|kid'?s|childrens?|toddlers?|baby|babies|infants?|newborns?|"
    r"girls?|boys?|youth|juvenile|preschool)\b",
    re.IGNORECASE,
)
_KIDS_APPAREL_GARMENT = re.compile(
    r"\b(?:shirts?|tees?|t-?shirts?|tops?|sleeves?|long\s+sleeve|pajamas?|"
    r"pjs?|outfits?|dress(?:es)?|hoodies?|pants?|jeans?|shorts?|skirts?|"
    r"leggings?|rompers?|onesies?|bodysuits?|clothing|apparel|swimwear|"
    r"jackets?|coats?|sweaters?|blouses?|socks?|underwear|sleepwear|"
    r"gowns?|jumpsuits?|overalls?)\b",
    re.IGNORECASE,
)
# Garments that are kids clothing by themselves (no adult market), so an
# explicit toddler/baby subject is not required in the title.
_KIDS_ONLY_GARMENT = re.compile(
    r"\b(?:onesies?|rompers?|bodysuits?)\b",
    re.IGNORECASE,
)


def is_kids_apparel_text(text: str) -> bool:
    """True for kids/toddler/baby apparel titles (kids toys are not apparel)."""
    cleaned = " ".join(str(text or "").split())
    if not cleaned:
        return False
    if _KIDS_ONLY_GARMENT.search(cleaned) and re.search(
        r"\b(?:baby|babies|toddler|infant|newborn|kids?|child)\b",
        cleaned,
        re.IGNORECASE,
    ):
        return True
    return bool(
        _KIDS_APPAREL_SUBJECT.search(cleaned)
        and _KIDS_APPAREL_GARMENT.search(cleaned)
    )


def public_bar_failure(price: float, savings: float, discount: float) -> str | None:
    """Name the public value-bar leg a deal fails, or None when it passes."""
    if price < PUBLIC_BAR_MIN_PRICE and savings < PUBLIC_BAR_GLITCH_SAVINGS:
        return "price"
    if savings < PUBLIC_BAR_MIN_SAVINGS:
        return "savings"
    if discount < PUBLIC_BAR_MIN_DISCOUNT and savings < PUBLIC_BAR_BIG_SAVINGS:
        return "discount"
    return None


def _card_title_text(card: Any) -> str:
    parts = [str(getattr(card, "label", "") or "")]
    embed = getattr(card, "embed", None)
    if embed is not None:
        parts.append(str(getattr(embed, "title", "") or ""))
    return " ".join(parts)


def public_value_bar_rejection_reason(card: Any) -> str | None:
    """Owner-approved bar for global-catalog public posts: kids apparel and
    consumables never post publicly, and a deal must be worth real money —
    price >= $25, savings >= $15, and (discount >= 50% or savings >= $40)."""
    title_text = _card_title_text(card)
    if is_kids_apparel_text(title_text):
        return "kids_apparel_not_public"
    # Reuse the Dec 11 public-extreme consumable classifier (PR #402);
    # imported lazily so this module stays importable if that module moves.
    try:
        from types import SimpleNamespace

        from sniperplug.services.walmart_extreme_price_signals import (
            is_public_consumable,
        )

        probe = SimpleNamespace(
            title=title_text,
            parent_title="",
            variant_attributes=variant_attrs(card),
        )
        if is_public_consumable(probe):
            return "consumable_not_public"
    except Exception:  # noqa: BLE001 - classifier failure must not open the gate
        return "consumable_check_failed"
    current = current_price(card)
    reference = reference_price(card)
    if current is None or reference is None or reference <= current:
        return "public_value_bar:missing_prices"
    savings = reference - current
    discount = savings / reference * 100 if reference > 0 else 0.0
    failure = public_bar_failure(current, savings, discount)
    if failure:
        return (
            f"below_public_value_bar:{failure}:"
            f"price={current:.2f},savings={savings:.2f},discount={discount:.2f}"
        )
    return None


PUBLIC_SCOUT_VALUE_TERMS = (
    "walmart cash",
    "coupon from api",
    "walmart api savings",
    "walmart api promo",
    "api promo cap",
    "rough spread",
    "flip/value lead",
    "profit",
    "margin",
)


def card_text(card: Any, *, source_label: str = "", skip_fields: tuple[str, ...] = ()) -> str:
    parts: list[str] = [str(source_label or ""), str(getattr(card, "label", "") or ""), str(getattr(card, "url", "") or "")]
    embed = getattr(card, "embed", None)
    if embed is not None:
        parts.append(str(getattr(embed, "title", "") or ""))
        parts.append(str(getattr(embed, "description", "") or ""))
        for field in getattr(embed, "fields", []) or []:
            if skip_fields and str(getattr(field, "name", "") or "") in skip_fields:
                continue
            parts.append(str(getattr(field, "name", "") or ""))
            parts.append(str(getattr(field, "value", "") or ""))
    return " ".join(parts)


def float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.replace("$", "").replace(",", "").strip().rstrip("%")
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_review_or_watchlist(card: Any, *, source_label: str = "") -> bool:
    # SniperPlug's own lane-proof explanation lists what did *not* bypass the
    # gate (e.g. "scout leads"); it must never count as a review marker.
    text = card_text(card, source_label=source_label, skip_fields=(PUBLIC_DEAL_LANE_FIELD,)).lower()
    blocked_terms = (
        "watchlist",
        "review-only",
        "review only",
        "private only",
        "staff review",
        "scout lead",
        "public scout lane",
        "private scout",
        "not verified",
        "not a verified",
        "not blind-buy",
        "not deal proof",
        "shown even without walmart markdown proof",
    )
    return any(term in text for term in blocked_terms)


def variant_attrs(card: Any) -> dict[str, Any]:
    attrs = getattr(card, "variant_attributes", None)
    if isinstance(attrs, dict):
        return attrs
    candidate = getattr(card, "candidate", None)
    attrs = getattr(candidate, "variant_attributes", None)
    if isinstance(attrs, dict):
        return attrs
    deal = getattr(card, "deal", None)
    attrs = getattr(deal, "variant_attributes", None)
    if isinstance(attrs, dict):
        return attrs
    return {}


def attr_value(card: Any, *names: str) -> Any:
    for name in names:
        value = getattr(card, name, None)
        if value not in (None, ""):
            return value
    attrs = variant_attrs(card)
    for name in names:
        for key in (name, camel_name(name)):
            value = attrs.get(key)
            if value not in (None, ""):
                return value
    return None


def camel_name(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(part[:1].upper() + part[1:] for part in parts[1:])


def normalized_lane(card: Any) -> str:
    explicit = str(attr_value(card, "deal_lane", "dealLane") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if explicit:
        return explicit
    condition = normalized_condition(attr_value(card, "api_condition", "condition"))
    if is_open_box_condition(condition):
        return LANE_OPEN_BOX_LIKE_NEW
    if is_restored_condition(condition):
        return LANE_RESTORED_REFURBISHED
    if is_used_condition(condition):
        return LANE_USED
    attrs = variant_attrs(card)
    if attrs.get("priceMemoryIdentity") or attrs.get("priceMemoryReason"):
        return LANE_PRICE_MEMORY_DROP
    if attrs.get("walmartCashSavings") or attrs.get("walmartCashAmount") or attrs.get("walmartCashReward"):
        return LANE_WALMART_CASH
    if attrs.get("onePayCashback") or attrs.get("onepayCashback"):
        return LANE_ONEPAY
    if attrs.get("cartPromo") or attrs.get("apiPromotionText") or attrs.get("apiPromotionSavingsCap"):
        return LANE_CART_PROMO
    if str(attrs.get("clearance") or "").lower() == "yes":
        return LANE_CLEARANCE
    if str(attrs.get("rollback") or "").lower() == "yes":
        return LANE_ROLLBACK
    return LANE_VERIFIED_MARKDOWN


def normalized_condition(value: Any) -> str:
    return " ".join(str(value or "").replace("_", " ").replace("-", " ").lower().split())


def is_open_box_condition(condition: str) -> bool:
    text = normalized_condition(condition)
    return any(term.replace("-", " ") in text for term in OPEN_BOX_CONDITION_TERMS)


def is_restored_condition(condition: str) -> bool:
    text = normalized_condition(condition)
    return any(term in text for term in RESTORED_CONDITION_TERMS)


def is_used_condition(condition: str) -> bool:
    text = normalized_condition(condition)
    return bool(USED_CONDITION_PATTERN.search(text))


def has_low_trust_reference(card: Any, *, source_label: str = "") -> bool:
    if normalized_lane(card) == LANE_PRICE_MEMORY_DROP:
        return False
    attrs = variant_attrs(card)
    trusted = str(attrs.get("referencePriceTrusted") or "").strip().lower()
    if trusted == "no":
        return True
    text = card_text(card, source_label=source_label).lower()
    return any(term in text for term in LOW_TRUST_REFERENCE_TERMS)


def has_real_price(card: Any) -> bool:
    return current_price(card) is not None


def current_price(card: Any) -> float | None:
    return float_or_none(attr_value(card, "api_current_price", "current_price", "apiCurrentPrice"))


def reference_price(card: Any) -> float | None:
    return float_or_none(attr_value(card, "api_reference_price", "typical_price", "apiReferencePrice", "trustedReferencePrice"))


def structured_discount(card: Any) -> float | None:
    explicit = float_or_none(attr_value(card, "api_discount_percent", "apiDiscountPercent"))
    if explicit is not None:
        return explicit
    current = current_price(card)
    reference = reference_price(card)
    if current is not None and reference is not None and reference > 0 and reference > current:
        return (reference - current) / reference * 100
    return float_or_none(getattr(card, "discount", None))


def direct_product_url(card: Any) -> str:
    url = str(attr_value(card, "direct_product_url", "directProductUrl") or getattr(card, "url", "") or "").strip()
    if not url:
        return ""
    lowered = url.lower()
    if "walmart.com/ip/" not in lowered and "walmart.com/" not in lowered:
        return ""
    return url


def cross_retailer_proof_price(card: Any) -> float | None:
    """Twin price of a live cross-retailer proof attached to the card.

    Owner OR rule (2026-12-12): a post counts as verified when the existing
    structured proof holds OR a cross-retailer proof exists — another
    tracked retailer genuinely selling the same product for more, found by
    a real search at post time (see services/cross_retailer_verify.py).
    The proof object is duck-typed here so this module never imports the
    cross-retailer service (which imports from this module).
    """

    proof = getattr(card, "cross_retailer_proof", None)
    cents = getattr(proof, "twin_price_cents", None)
    if cents is None:
        return None
    try:
        twin = float(cents) / 100.0
    except (TypeError, ValueError):
        return None
    current = current_price(card)
    if current is None or twin <= current:
        return None
    return twin


def has_structured_reference_proof(card: Any) -> bool:
    if reference_price(card) is not None:
        return True
    reference_path = attr_value(card, "api_reference_path", "apiReferencePath", "trustedReferenceSource")
    if reference_path:
        return True
    return cross_retailer_proof_price(card) is not None


def display_reference_without_proof(card: Any, *, source_label: str = "") -> bool:
    if has_structured_reference_proof(card):
        return False
    text = card_text(card, source_label=source_label).lower()
    return any(term in text for term in DISPLAY_REFERENCE_TERMS)


def has_global_exact_offer_memory_proof(card: Any) -> bool:
    """Require a complete, internally consistent exact-offer memory proof.

    A legacy identity string or trusted marker alone is deliberately rejected.
    The public gate recomputes the fingerprint from the stored proof components,
    checks the exact-detail item against the Walmart URL, and binds the selected
    offer and stable reference source before allowing an observed-price post.
    """

    attrs = variant_attrs(card)
    identity = str(attrs.get("priceMemoryIdentity") or "").strip()
    item_id = str(attrs.get("priceMemoryItemId") or "").strip()
    offer_id = str(attrs.get("priceMemoryOfferId") or "").strip()
    seller_key = str(attrs.get("priceMemorySellerKey") or "").strip()
    variant_key = str(attrs.get("priceMemoryVariantKey") or "").strip()
    condition_key = str(attrs.get("priceMemoryConditionKey") or "").strip()
    fulfillment_key = str(attrs.get("priceMemoryFulfillmentKey") or "").strip()
    exact_item_id = str(attrs.get("exactDetailItemId") or "").strip()
    exact_detail_verified = str(attrs.get("exactDetailPriceProof") or "").strip().lower() == "yes"
    trusted = str(attrs.get("referencePriceTrusted") or "").strip().lower() == "yes"
    trusted_source = str(attrs.get("trustedReferenceSource") or "").strip()
    api_source = str(attr_value(card, "api_reference_path", "apiReferencePath") or "").strip()

    try:
        confirmations = int(str(attrs.get("priceMemoryStableConfirmations") or "0").strip())
    except (TypeError, ValueError):
        confirmations = 0

    if not identity.startswith(GLOBAL_EXACT_OFFER_IDENTITY_PREFIX):
        return False
    digest = identity[len(GLOBAL_EXACT_OFFER_IDENTITY_PREFIX) :]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    if not item_id.isdigit() or exact_item_id != item_id or not exact_detail_verified:
        return False
    if not offer_id or not seller_key or not condition_key or not fulfillment_key:
        return False
    if not re.fullmatch(r"[0-9a-f]{64}", variant_key):
        return False
    if confirmations < MIN_GLOBAL_EXACT_OFFER_CONFIRMATIONS:
        return False
    if not trusted or trusted_source != GLOBAL_EXACT_OFFER_REFERENCE_SOURCE:
        return False
    if api_source != GLOBAL_EXACT_OFFER_REFERENCE_SOURCE:
        return False

    selected_offer = str(attr_value(card, "selected_offer_id") or "").strip()
    if not selected_offer or selected_offer != offer_id:
        return False

    url_item_id = walmart_item_id_from_url(direct_product_url(card))
    if url_item_id != item_id:
        return False

    trusted_reference = float_or_none(attrs.get("trustedReferencePrice"))
    current = current_price(card)
    reference = reference_price(card)
    if current is None or reference is None or reference <= current:
        return False
    if trusted_reference is None or abs(trusted_reference - reference) > 0.001:
        return False

    payload = {
        "version": GLOBAL_EXACT_OFFER_IDENTITY_VERSION,
        "item_id": item_id,
        "offer_id": offer_id,
        "seller_key": seller_key,
        "variant_key": variant_key,
        "condition_key": condition_key,
        "fulfillment_key": fulfillment_key,
    }
    expected_digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    return digest == expected_digest


def walmart_item_id_from_url(url: Any) -> str:
    match = re.search(r"/ip/(?:[^/?#]+/)?(\d+)", str(url or ""))
    return match.group(1) if match else ""


def public_deal_rejection_reason(
    card: Any,
    *,
    source_label: str = "",
    min_discount: int = DEFAULT_STARTING_DEAL_PERCENT,
    public_value_bar: bool = False,
) -> str | None:
    jewelry_reason = card_jewelry_rejection_reason(card)
    if jewelry_reason:
        return jewelry_reason
    if public_value_bar:
        bar_reason = public_value_bar_rejection_reason(card)
        if bar_reason:
            return bar_reason
    if is_review_or_watchlist(card, source_label=source_label):
        return "review_or_watchlist"
    # A live cross-retailer proof is independent verification: it satisfies
    # the owner's OR rule even when the retailer's own reference is
    # low-trust, because the twin listing was really searched at post time.
    if has_low_trust_reference(card, source_label=source_label) and cross_retailer_proof_price(card) is None:
        return "low_trust_reference"
    if display_reference_without_proof(card, source_label=source_label):
        return "display_reference_without_structured_proof"
    if not has_real_price(card):
        return "missing_current_price"
    if not direct_product_url(card):
        return "missing_direct_walmart_url"
    lane = normalized_lane(card)
    if lane in PRIVATE_PROMO_LANES:
        return f"private_promo_lane:{lane}"
    discount = structured_discount(card) or 0.0
    if discount < max(1, int(min_discount)):
        return f"below_threshold:{discount:.2f}<{max(1, int(min_discount))}"
    if lane == LANE_PRICE_MEMORY_DROP:
        if not has_global_exact_offer_memory_proof(card):
            return "price_memory_proof_incomplete"
        return None
    condition = normalized_condition(attr_value(card, "api_condition", "condition"))
    if lane == LANE_VERIFIED_MARKDOWN and is_used_condition(condition):
        # Fail closed on labeling: a used offer must travel the labeled
        # used lane below, never the plain verified-markdown lane, however
        # its deal_lane happened to be set upstream.
        return "used_condition_not_labeled"
    if lane in {LANE_OPEN_BOX_LIKE_NEW, LANE_RESTORED_REFURBISHED, LANE_USED}:
        if not condition:
            return "condition_missing"
        if not has_structured_reference_proof(card):
            return "condition_reference_proof_missing"
        if lane == LANE_OPEN_BOX_LIKE_NEW and not is_open_box_condition(condition):
            return "open_box_condition_mismatch"
        if lane == LANE_RESTORED_REFURBISHED and not is_restored_condition(condition):
            return "restored_condition_mismatch"
        if lane == LANE_USED and not is_used_condition(condition):
            return "used_condition_mismatch"
    if lane not in PUBLIC_PRICE_LANES and lane not in {LANE_CLEARANCE, LANE_ROLLBACK}:
        return f"unsupported_public_lane:{lane or 'unknown'}"
    return None


def has_verified_api_threshold_discount(card: Any, *, source_label: str = "", min_discount: int = DEFAULT_STARTING_DEAL_PERCENT, public_value_bar: bool = False) -> bool:
    return public_deal_rejection_reason(
        card,
        source_label=source_label,
        min_discount=min_discount,
        public_value_bar=public_value_bar,
    ) is None


def is_public_deal_candidate(card: Any, *, source_label: str = "", min_discount: int = DEFAULT_STARTING_DEAL_PERCENT, public_value_bar: bool = False) -> bool:
    return has_verified_api_threshold_discount(card, source_label=source_label, min_discount=min_discount, public_value_bar=public_value_bar)


def prepare_public_deal_candidate(card: Any, *, source_label: str = "", min_discount: int = DEFAULT_STARTING_DEAL_PERCENT, public_value_bar: bool = False) -> bool:
    if not is_public_deal_candidate(card, source_label=source_label, min_discount=min_discount, public_value_bar=public_value_bar):
        return False
    discount = structured_discount(card) or 0.0
    lane = normalized_lane(card)
    setattr(card, "should_alert", True)
    setattr(card, "deal_lane", lane)
    setattr(card, "api_current_price", current_price(card))
    setattr(card, "api_reference_price", reference_price(card))
    setattr(card, "api_discount_percent", discount)
    setattr(card, "direct_product_url", direct_product_url(card))
    embed = getattr(card, "embed", None)
    if isinstance(embed, discord.Embed) and not any(str(field.name or "") == PUBLIC_DEAL_LANE_FIELD for field in embed.fields):
        lane_label = public_lane_label(lane)
        if cross_retailer_proof_price(card) is not None and reference_price(card) is None:
            proof_copy = "live cross-retailer price check"
        else:
            proof_copy = "SniperPlug observed price memory" if lane == LANE_PRICE_MEMORY_DROP else "Walmart/API structured math"
        embed.add_field(name=PUBLIC_DEAL_LANE_FIELD, value=(f"Posted as **{lane_label}** because {proof_copy} is **{discount:.0f}%**, meeting this server's **{int(min_discount)}%+** public deal threshold. Walmart Cash, OnePay, cart promos, scout leads, marketplace comps, and display-only MSRP text did not bypass this gate."), inline=False)
    return True


def public_lane_label(lane: str) -> str:
    labels = {LANE_VERIFIED_MARKDOWN: "Verified Markdown", LANE_PRICE_MEMORY_DROP: "Observed Price Drop", LANE_OPEN_BOX_LIKE_NEW: "Open Box / Like New", LANE_RESTORED_REFURBISHED: "Restored / Refurbished", LANE_USED: "Used", LANE_CLEARANCE: "Clearance Markdown", LANE_ROLLBACK: "Rollback Markdown", LANE_PUBLIC_SCOUT: "Public Scout"}
    return labels.get(lane, lane.replace("_", " ").title())


def existing_score(card: Any) -> int:
    try:
        return int(float(getattr(card, "score", 0) or 0))
    except (TypeError, ValueError):
        return 0


def public_scout_signal_score(card: Any, *, source_label: str = "") -> int:
    """Score review cards using their embedded hard-value proof.

    Review candidate cards are usually created with score=0, so the public scout
    gate must derive a score from API promo/coupon/cash or comp-profit fields.
    Search-route match text alone deliberately earns only a small bonus.
    """

    text = card_text(card, source_label=source_label).lower()
    score = existing_score(card)
    if has_real_price(card):
        score += 10
    if direct_product_url(card):
        score += 10
    discount = structured_discount(card) or 0.0
    if discount >= 40:
        score += 35
    elif discount >= 25:
        score += 20

    if "coupon from api" in text:
        score += 80
    if "walmart cash" in text:
        score += 80
    if "walmart api savings" in text or "walmart api promo" in text or "api promo cap" in text:
        score += 80
    if "rough spread" in text or "flip/value lead" in text or "profit" in text or "margin" in text:
        score += 85

    if "search route match" in text or "direct search match" in text or "exact product match" in text:
        score += 8
    if "stock: **available" in text or "available online" in text:
        score += 5
    if "rollback" in text:
        score += 5
    if "clearance" in text:
        score += 5

    if has_low_trust_reference(card, source_label=source_label) and not any(term in text for term in ("coupon from api", "walmart cash", "walmart api savings", "walmart api promo", "api promo cap", "rough spread", "profit", "margin")):
        score -= 50
    if any(term in text for term in ("out of stock", "sold out", "not available online")):
        score -= 60
    return max(0, min(150, int(score)))


def has_public_scout_value_signal(card: Any, *, source_label: str = "") -> bool:
    text = card_text(card, source_label=source_label).lower()
    return any(term in text for term in PUBLIC_SCOUT_VALUE_TERMS)


def is_public_scout_candidate(card: Any, *, source_label: str = "", min_score: int = 95) -> bool:
    text = card_text(card, source_label=source_label).lower()
    if not has_real_price(card):
        return False
    if not direct_product_url(card):
        return False
    if any(term in text for term in ("out of stock", "sold out", "not available online")):
        return False
    if not has_public_scout_value_signal(card, source_label=source_label):
        return False
    if has_low_trust_reference(card, source_label=source_label) and not any(term in text for term in ("coupon from api", "walmart cash", "walmart api savings", "walmart api promo", "api promo cap", "rough spread", "profit", "margin")):
        return False
    return public_scout_signal_score(card, source_label=source_label) >= max(1, int(min_score))


def prepare_public_scout_candidate(card: Any, *, source_label: str = "", min_score: int = 95) -> bool:
    if not is_public_scout_candidate(card, source_label=source_label, min_score=min_score):
        return False
    score = public_scout_signal_score(card, source_label=source_label)
    setattr(card, "score", max(existing_score(card), score))
    setattr(card, "should_alert", True)
    setattr(card, "deal_lane", LANE_PUBLIC_SCOUT)
    setattr(card, "direct_product_url", direct_product_url(card))
    embed = getattr(card, "embed", None)
    if isinstance(embed, discord.Embed) and not any(str(field.name or "") == PUBLIC_SCOUT_LANE_FIELD for field in embed.fields):
        embed.add_field(
            name=PUBLIC_SCOUT_LANE_FIELD,
            value=(
                f"Posted as **Public Scout**, not Verified Markdown. Scout score: **{score}/150**. SniperPlug found a hard value signal, but this did **not** pass the trusted Walmart markdown gate. Recheck price, seller, selected option, stock, and comps before buying."
            ),
            inline=False,
        )
    return True


def select_public_deal_candidates(cards: list[Any], *, source_label: str = "", min_discount: int = DEFAULT_STARTING_DEAL_PERCENT, limit: int = 5, public_value_bar: bool = False) -> list[Any]:
    selected: list[Any] = []
    for card in cards:
        if prepare_public_deal_candidate(card, source_label=source_label, min_discount=min_discount, public_value_bar=public_value_bar):
            selected.append(card)
        if len(selected) >= max(1, int(limit)):
            break
    return selected
