from __future__ import annotations

"""Marketplace-comp trigger: a cheap third-party offer buys an exact look.

Walmart's catalog payloads carry ``bestMarketplacePrice`` — the cheapest
marketplace offer on the item — alongside the selected (buy-box) offer.
The bot stores it on discovery candidates as ``marketplaceCompPrice``
context ("not selected offer or was/regular price; use for flip
research only"). Queueing and foreground exact-detail selection,
however, keyed entirely off the *selected* offer's apparent discount:
an item whose selected offer sits at a normal price was scheduled like
any other normal item, even when a third-party seller on the same item
was offering it at a price-error level. The sibling-offer walk (which
reads every offer on an exact-checked item and can surface that cheap
offer as an opt-in extreme lead) only runs on items that reach exact
detail, so the cheap comp never got its item looked at.

This module is the detector that closes that gap, and nothing more:

* when a discovery candidate's marketplace comp is at or below 20% of
  a Walmart-returned list reference of at least $50 (the shared
  price-error ratio, via ``is_price_error_ratio`` /
  ``walmart_listed_reference`` — the $99.99 placeholder list is already
  excluded there), the item is *triggered*;
* a triggered item earns the same scheduling priority as an extreme
  selected-offer discovery in the exact-detail queue and the
  foreground enrichment selection, and an already-verified queue row
  for it is rearmed for a fresh exact look (bounded by a per-item
  cooldown in the bulk enqueue);
* the comp alone NEVER creates a lead, a card, or a post. It buys one
  exact-detail look; every downstream gate (exact identity, shipping,
  the sibling walk's own fail-closed rules, the lead lanes' gates)
  decides what the look is worth.

When the selected offer itself is already at an extreme ratio, the
detector stays out of the way: the existing extreme-discovery path
owns that item and a comp trigger would only double-schedule it.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sniperplug.services.walmart_extreme_price_signals import (
    is_price_error_ratio,
    walmart_listed_reference,
)

# Same scheduling weight as an extreme selected-offer discovery
# (walmart_exact_price_enrichment._enrichment_priority): a comp at a
# price-error ratio is the same strength of scheduling signal, pointed
# at a different offer on the same item.
COMP_TRIGGER_PRIORITY_BONUS = 400.0

# A verified queue row rearmed by a comp trigger is not rearmed again
# until this long after its last verification, however often scans
# rediscover the comp. One fresh exact look per item per window is
# what the trigger promises; the exact lane's own recheck cadence owns
# everything after that.
COMP_TRIGGER_REARM_COOLDOWN = timedelta(hours=6)

COMP_TRIGGER_ATTR = "marketplaceCompTrigger"
COMP_TRIGGER_PRICE_ATTR = "marketplaceCompTriggerPrice"


@dataclass(frozen=True)
class CompTrigger:
    comp_price: float
    listed_reference: float


def _positive(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        number = float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError, AttributeError):
        return None
    return number if number > 0 else None


def marketplace_comp_trigger(candidate: Any) -> CompTrigger | None:
    """Return the trigger when this candidate's marketplace comp is at
    a price-error ratio against the item's list reference, else None.
    """

    if candidate is None:
        return None
    attrs = getattr(candidate, "variant_attributes", None) or {}
    comp = _positive(attrs.get("marketplaceCompPrice"))
    if comp is None:
        return None
    listed = walmart_listed_reference(candidate)
    if listed is None:
        return None
    if not is_price_error_ratio(comp, listed):
        return None
    selected = _positive(
        getattr(candidate, "api_current_price", None)
        or getattr(candidate, "current_price", None)
    )
    if selected is not None and is_price_error_ratio(selected, listed):
        # The selected offer is itself the anomaly; the existing
        # extreme-discovery scheduling already owns this item.
        return None
    return CompTrigger(comp_price=comp, listed_reference=listed)
