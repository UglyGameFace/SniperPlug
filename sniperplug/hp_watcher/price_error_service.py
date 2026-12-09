from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sniperplug.hp_watcher.client import HPStoreClient
from sniperplug.hp_watcher.parser import HPPriceOffer, parse_hp_services_price_response
from sniperplug.hp_watcher.service import (
    HPWatcherService,
    _candidate_for_hp_offer,
    confirm_exact_hp_offer,
    offer_requires_exact_confirmation,
)
from sniperplug.hp_watcher.storage import (
    PRODUCT_TABLE,
    CatalogProduct,
    products_by_catalog_entry_ids,
    record_exact_offer,
    set_health_value,
    store_offer_failure,
)
from sniperplug.services.verified_retailer_events import publish_verified_retailer_event


# ---------------------------------------------------------------------------
# Product classification for the HP deal hunt.
#
# The owner only wants profitable, resellable physical products. Warranty
# plans, support plans, Care Packs and other services are out of the hunt
# entirely: they are never claimed for offer polling and can never publish.
# Actual computers get the protected fast lane; every other physical product
# (printers, monitors, mice, toner, ...) stays in the normal background
# rotation.
#
# Classification reads the product URL slug first because the slug is the
# product's own store identity; catalog titles are occasionally scraped from
# a neighbouring product (measured live: service-plan titles sitting on real
# laptop rows and laptop titles sitting on service-plan rows). The title is
# the fallback when the slug alone is inconclusive.
# ---------------------------------------------------------------------------

#: Phrases that mark a warranty / support / service plan. A bare "warranty"
#: or "support" is NOT enough: real computers ship "with 3 Yr Warranty &
#: Wolf Pro Security" in their titles and must stay in the hunt.
PLAN_PHRASES: tuple[str, ...] = (
    "care pack",
    "carepack",
    "pickup and return",
    "pickup & return",
    "post warranty",
    "post-warranty",
    "onsite",
    "offsite",
    "advance exchange",
    "next business day",
    "next bus day",
    "next day exchange",
    "defective media retention",
    "hardware support",
    "hw support",
    "tech support",
    "support service",
    "service plan",
    "protection plan",
    "extended warranty",
    "extended service",
    "accidental damage",
    "active care",
    "tech care",
    "foundation care",
    "installation service",
    "smartfriend",
    "exchange service",
)

#: Words that mark an actual computer. Deliberately err toward inclusion:
#: a real computer classified out of the fast lane is the failure this lane
#: exists to prevent. Brand lines shared with printers/accessories (Envy,
#: Pavilion, OMEN) are not markers on their own — those computers also carry
#: a form-factor word (laptop / desktop / ...).
COMPUTER_MARKERS: tuple[str, ...] = (
    "laptop",
    "notebook",
    "desktop",
    "workstation",
    "all-in-one",
    "all in one",
    "chromebook",
    "omnibook",
    "elitebook",
    "probook",
    "zbook",
    "victus",
    "spectre",
    "thin client",
    "elitedesk",
    "eliteboard",
    "elitestudio",
    "prostudio",
    "omnistudio",
    "zgx",
    "mini pc",
)


def _normalized_text(value: str) -> str:
    text = str(value or "").lower()
    text = text.replace("®", " ").replace("™", " ")
    return re.sub(r"[^a-z0-9&]+", " ", text).strip()


def _slug_text(product_url: str) -> str:
    slug = str(product_url or "").rsplit("/pdp/", 1)[-1]
    slug = slug.split("?", 1)[0].split("#", 1)[0]
    return _normalized_text(slug)


#: Carry accessories whose names borrow the word "laptop". They are physical
#: products (background rotation), never fast-lane computers. A real wearable
#: PC like the "Z VR Backpack G1 Workstation" is rescued by its workstation
#: marker, which is checked first.
ACCESSORY_PHRASES: tuple[str, ...] = (
    "laptop backpack",
    "laptop sleeve",
    "laptop bag",
    "laptop case",
    "laptop tote",
    "laptop carrying",
)


def _classify_text(text: str) -> str | None:
    if not text:
        return None
    padded = f" {text} "
    if any(f" {phrase} " in padded or text.endswith(f" {phrase}") for phrase in PLAN_PHRASES):
        return "plan"
    if text.endswith(" service"):
        # "McAfee LiveSafe - 2 Year - Service" style software services.
        return "plan"
    if "workstation" not in text and any(phrase in text for phrase in ACCESSORY_PHRASES):
        return "physical"
    if any(marker in text for marker in COMPUTER_MARKERS):
        return "computer"
    return None


def classify_hp_product(title: str, product_url: str) -> str:
    """Return "plan", "computer" or "physical" for one catalog product.

    "plan" products (warranty/support/service plans) are excluded from the
    deal hunt entirely. "computer" products own the protected fast lane.
    Everything else is a physical product in the normal background rotation.
    """

    for text in (_slug_text(product_url), _normalized_text(title)):
        result = _classify_text(text)
        if result is not None:
            return result
    combined = f"{_slug_text(product_url)} {_normalized_text(title)}"
    return _classify_text(combined) or "physical"


def is_service_plan_product(product: CatalogProduct) -> bool:
    return classify_hp_product(product.title, product.product_url) == "plan"


def is_computer_product(product: CatalogProduct) -> bool:
    return classify_hp_product(product.title, product.product_url) == "computer"


class HPPriceErrorWatcherService(HPWatcherService):
    """HP watcher tuned for expensive, extreme-discount price-error alerts.

    The base watcher still owns sitemap discovery, exact identity parsing, price
    history, fail-closed verification, and health reporting. This subclass only
    replaces offer scheduling/publication so expensive products receive protected
    polling capacity and cheap accessories cannot generate HP public events.
    """

    async def initialize(self) -> None:
        await super().initialize()
        await set_health_value(
            self.db,
            "price_error_policy",
            (
                f"reference_floor={self.settings.big_ticket_min_reference_price:.2f},"
                f"discount_floor={self.settings.price_error_min_discount_percent},"
                f"big_ticket_interval_s={self.settings.big_ticket_offer_interval_seconds},"
                "lane=computers_fast_plans_excluded,family_attribution=v1,"
                f"tier1_floor={self.settings.tier1_min_reference_price:.2f},"
                f"tier1_batch={self.settings.tier1_offer_batch_size},"
                f"tier2_interval_s={self.settings.tier2_offer_interval_seconds}"
            ),
        )

    async def _process_offers(self, client: HPStoreClient) -> tuple[int, int, int, int, int]:
        # Two rounds per cycle. Round A is Tier 1 only — computers worth
        # at least the Tier-1 floor (default $1,000): the deals that are
        # gone within minutes. It claims a large batch of Tier-1 families
        # (default 200 entry IDs in one request; HP's price service was
        # probed live 2026-12-09 returning 200/200 rows for a 200-ID
        # request) so the whole Tier-1 pool rotates in a handful of
        # cycles. Round B is the standard claim: Tier-2 computers
        # ($200-999) in the protected lane, then never-seen products,
        # then the background catalog. Tier-1 products served in round A
        # are rescheduled before round B claims, so round B naturally
        # flows to Tier 2 and background instead of re-claiming them.
        totals = [0, 0, 0, 0, 0]
        tier1_products = await claim_price_error_offer_batch(
            self.db,
            limit=self.settings.tier1_offer_batch_size,
            minimum_reference_price=self.settings.big_ticket_min_reference_price,
            tier1_min_reference_price=self.settings.tier1_min_reference_price,
            tier1_only=True,
        )
        if tier1_products:
            result = await self._process_claimed_offers(client, tier1_products)
            totals = [total + value for total, value in zip(totals, result)]
        products = await claim_price_error_offer_batch(
            self.db,
            limit=self.settings.offer_batch_size,
            minimum_reference_price=self.settings.big_ticket_min_reference_price,
            tier1_min_reference_price=self.settings.tier1_min_reference_price,
        )
        if products:
            result = await self._process_claimed_offers(client, products)
            totals = [total + value for total, value in zip(totals, result)]
        return tuple(totals)  # type: ignore[return-value]

    async def _process_claimed_offers(
        self, client: HPStoreClient, products: list[CatalogProduct]
    ) -> tuple[int, int, int, int, int]:
        if not products:
            return 0, 0, 0, 0, 0

        # HP's price service answers per catalog entry ID, and an entry ID
        # is a product FAMILY, not a single SKU: it returns exactly one row
        # per ID, priced for whichever single variant SKU it currently maps
        # to that ID (measured live 2026-12-09: the ZBook family ID holding
        # 68 catalog SKUs returned only DP0Z5UA; a monitor family ID stored
        # for 8X530AA returned only 8J9G2AA). The product pages expose no
        # per-SKU entry ID, so the stored pairing cannot be "repaired" —
        # instead each family is requested once and the returned row is
        # attributed to the catalog product whose stored (entry ID, SKU)
        # pair matches it exactly. That product was usually NOT the claimed
        # one, which is precisely the blind set: siblings whose SKU was not
        # the family's currently-mapped variant failed every poll with
        # "omitted the exact claimed product identity" (581 products at
        # >=10 consecutive failures, 749 never priced, live 2026-12-09).
        # The identity gate is unchanged: record_exact_offer still refuses
        # any offer whose (entry ID, SKU) does not match its product
        # exactly, and price errors still need the independent cache-busted
        # confirmation, which re-requests the same entry ID and must agree
        # on the attributed product's exact SKU.
        claimed_by_entry: dict[str, list[CatalogProduct]] = {}
        for product in products:
            claimed_by_entry.setdefault(product.catalog_entry_id, []).append(product)
        representatives: list[CatalogProduct] = []
        covered_keys: list[str] = []
        for siblings in claimed_by_entry.values():
            # Prefer the sibling HP priced most recently (it has a stored
            # price) as the family's representative; the rest were covered
            # by the same single request and are rescheduled without a
            # failure mark.
            siblings.sort(
                key=lambda item: (
                    item.previous_current_price is None,
                    -(item.previous_current_price or 0.0),
                )
            )
            representatives.append(siblings[0])
            covered_keys.extend(item.product_key for item in siblings[1:])

        requested_ids = [product.catalog_entry_id for product in representatives]
        try:
            document = await client.fetch_price_batch(requested_ids)
            offers = await asyncio.to_thread(
                parse_hp_services_price_response,
                document.text,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - keep every claimed product retryable.
            await store_offer_failure(
                self.db,
                product_keys=[product.product_key for product in representatives],
                error=f"{type(error).__name__}: {error}",
            )
            await reschedule_products(
                self.db,
                product_keys=covered_keys,
                delay=timedelta(minutes=self.settings.normal_offer_interval_minutes),
            )
            return len(representatives), 0, len(representatives), 0, 0

        family = await products_by_catalog_entry_ids(self.db, requested_ids)
        for entry_id, siblings in claimed_by_entry.items():
            known = {item.product_key for item in family.get(entry_id, [])}
            for item in siblings:
                if item.product_key not in known:
                    family.setdefault(entry_id, []).append(item)

        verified = failures = events = confirmations = 0
        returned_ids: set[str] = set()
        big_ticket_keys: list[str] = []
        tier2_keys: list[str] = []
        background_keys: list[str] = []
        processed_keys: set[str] = set()

        for offer in offers:
            returned_ids.add(offer.product_id)
            product = next(
                (
                    item
                    for item in family.get(offer.product_id, [])
                    if item.sku == offer.sku
                ),
                None,
            )
            if product is None or product.product_key in processed_keys:
                # The returned variant is not a catalog product we carry,
                # or it was already recorded from this response.
                continue
            if is_service_plan_product(product):
                # Defense in depth: plans/services are out of the hunt even
                # if one is ever claimed — no history write, no event.
                continue
            processed_keys.add(product.product_key)
            try:
                big_ticket = is_big_ticket_product(
                    product,
                    offer,
                    minimum_reference_price=self.settings.big_ticket_min_reference_price,
                )
                price_error = is_big_ticket_price_error(
                    product,
                    offer,
                    minimum_reference_price=self.settings.big_ticket_min_reference_price,
                    minimum_discount_percent=self.settings.price_error_min_discount_percent,
                )

                if price_error and offer_requires_exact_confirmation(
                    product,
                    offer,
                    min_discount=self.settings.price_error_min_discount_percent,
                ):
                    offer = await confirm_exact_hp_offer(client, product, offer)
                    confirmations += 1
                    big_ticket = is_big_ticket_product(
                        product,
                        offer,
                        minimum_reference_price=self.settings.big_ticket_min_reference_price,
                    )
                    price_error = is_big_ticket_price_error(
                        product,
                        offer,
                        minimum_reference_price=self.settings.big_ticket_min_reference_price,
                        minimum_discount_percent=self.settings.price_error_min_discount_percent,
                    )

                decision = await record_exact_offer(
                    self.db,
                    product=product,
                    offer=offer,
                    # Cheap products still build exact history, but an impossible
                    # threshold prevents them from creating an outbox event.
                    min_event_discount_percent=(
                        self.settings.price_error_min_discount_percent if big_ticket else 100
                    ),
                    normal_interval_minutes=self.settings.normal_offer_interval_minutes,
                    markdown_interval_seconds=self.settings.markdown_offer_interval_seconds,
                )
                verified += 1
                # Fast reschedules belong to actual computers only, split
                # by value: Tier 1 (>= the Tier-1 floor) keeps the tightest
                # cadence (the big-ticket interval), Tier 2 computers get
                # the slower Tier-2 interval, and other big-ticket physical
                # products keep the normal cadence.
                if big_ticket and is_computer_product(product):
                    if (
                        _observed_value(product, offer)
                        >= self.settings.tier1_min_reference_price
                    ):
                        big_ticket_keys.append(product.product_key)
                    else:
                        tier2_keys.append(product.product_key)
                else:
                    background_keys.append(product.product_key)

                if not (decision.should_publish and price_error):
                    continue

                candidate = _candidate_for_hp_offer(product, offer, decision)
                candidate.deal_lane = "verified_price_error"
                candidate.variant_attributes.update(
                    {
                        "hpPriceErrorLane": "yes",
                        "hpBigTicketQualified": "yes",
                        "hpBigTicketMinimumReferencePrice": (
                            f"{self.settings.big_ticket_min_reference_price:.2f}"
                        ),
                        "hpPriceErrorMinimumDiscount": str(
                            self.settings.price_error_min_discount_percent
                        ),
                    }
                )
                candidate.signals.append(
                    "Extreme HP big-ticket markdown independently confirmed"
                )
                inserted = await publish_verified_retailer_event(
                    self.db,
                    event_key=decision.event_key,
                    retailer="hp",
                    product_key=product.product_key,
                    event_type=decision.event_type,
                    candidate=candidate,
                    source_verified_at=datetime.now(timezone.utc).isoformat(),
                )
                events += int(inserted)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - isolate one exact product.
                failures += 1
                await store_offer_failure(
                    self.db,
                    product_keys=[product.product_key],
                    error=f"{type(error).__name__}: {error}",
                )

        await reschedule_products(
            self.db,
            product_keys=big_ticket_keys,
            delay=timedelta(seconds=self.settings.big_ticket_offer_interval_seconds),
        )
        await reschedule_products(
            self.db,
            product_keys=tier2_keys,
            delay=timedelta(seconds=self.settings.tier2_offer_interval_seconds),
        )
        await reschedule_products(
            self.db,
            product_keys=background_keys,
            delay=timedelta(minutes=self.settings.normal_offer_interval_minutes),
        )
        # Claimed siblings covered by a family request that were not the
        # attributed product are not failures — the family answered; their
        # variant simply is not the one HP currently prices for the ID.
        # The same holds for the representative itself when the answer was
        # attributed to a sibling: the family was served, so it takes the
        # normal interval too (the attributed product drives any faster
        # family cadence through its own reschedule above). Without this,
        # an answered representative stays due and is re-claimed — and its
        # family re-requested — on the very next claim.
        answered_representatives = [
            product.product_key
            for product in representatives
            if product.catalog_entry_id in returned_ids
            and product.product_key not in processed_keys
        ]
        await reschedule_products(
            self.db,
            product_keys=[
                key
                for key in covered_keys + answered_representatives
                if key not in processed_keys
            ],
            delay=timedelta(minutes=self.settings.normal_offer_interval_minutes),
        )

        missing = [
            product.product_key
            for product in representatives
            if product.catalog_entry_id not in returned_ids
        ]
        if missing:
            failures += len(missing)
            await store_offer_failure(
                self.db,
                product_keys=missing,
                error="HP structured price response omitted the exact claimed product identity",
            )
        return len(representatives), verified, failures, events, confirmations


async def claim_price_error_offer_batch(
    db: Any,
    *,
    limit: int,
    minimum_reference_price: float,
    tier1_min_reference_price: float = 1000.0,
    tier1_only: bool = False,
    now: datetime | None = None,
) -> list[CatalogProduct]:
    """Reserve capacity for big-ticket computers, then classify/fill fairly.

    One standalone watcher process owns these claims. Known expensive actual
    computers are selected first, while all unused capacity immediately goes
    to never-seen products and then the slower background catalog. That keeps
    the fast lane responsive without preventing initial catalog warm-up.
    Warranty/support/service plans are never selected at all: the owner only
    wants profitable physical products, so no polling is spent on plans.

    The protected lane is value-tiered: Tier-1 computers (value at or above
    ``tier1_min_reference_price``) claim first but are capped at three
    quarters of the protected lane, so Tier-2 computers always keep
    protected slots even when Tier 1 is fully due — no tier can starve
    another. With ``tier1_only=True`` only the Tier-1 query runs (the
    dedicated Tier-1 round of each watcher cycle).
    """

    conn = db.require_conn()
    resolved_now = _utc(now)
    now_iso = resolved_now.isoformat()
    threshold_cents = max(1, int(round(float(minimum_reference_price) * 100)))
    tier1_threshold_cents = max(
        threshold_cents,
        int(round(float(tier1_min_reference_price) * 100)),
    )
    total_limit = max(1, int(limit))
    protected_limit = max(1, int(total_limit * 0.75))
    tier1_limit = max(1, int(protected_limit * 0.75))
    selected: list[CatalogProduct] = []
    selected_keys: set[str] = set()

    async def add_query(
        sql: str,
        params: tuple[Any, ...],
        wanted: int,
        *,
        keep: Any,
    ) -> None:
        if wanted <= 0:
            return
        # No fetch cap: rows are scanned in SQL order and filtered in Python
        # until `wanted` keepers are found or the result set is exhausted.
        # A capped fetch starves permanently — plans are never claimed, so
        # their offer_checked_at never advances, they age to the head of the
        # oldest-first queue, and once they outnumber the cap every claim
        # returns empty (live failure 2026-12-09). The due set is a few
        # thousand light rows, so a full scan per query is cheap.
        cursor = await conn.execute(sql, params)
        taken = 0
        for row in await cursor.fetchall():
            if taken >= wanted or len(selected) >= total_limit:
                break
            product = _catalog_product(row)
            if product.product_key in selected_keys:
                continue
            if not keep(product):
                # Service/warranty/support plans are never claimed; the
                # protected lane additionally keeps only actual computers.
                continue
            selected_keys.add(product.product_key)
            selected.append(product)
            taken += 1

    columns = (
        "product_key, product_url, sku, catalog_entry_id, title, image_url, "
        "current_price_cents, reference_price_cents, in_stock"
    )
    # Protected lane: big-ticket actual computers only, Tier 1 first.
    # Fetch every oldest-due big-ticket row and filter in Python, because
    # the plan / computer classification lives in classify_hp_product, not
    # in SQL. No fetch cap anywhere (see the starvation note in add_query).
    await add_query(
        f"""
        SELECT {columns}
        FROM {PRODUCT_TABLE}
        WHERE sku <> ''
          AND catalog_entry_id <> ''
          AND offer_checked_at IS NOT NULL
          AND MAX(
                COALESCE(current_price_cents, 0),
                COALESCE(reference_price_cents, 0)
              ) >= ?
          AND offer_next_check_at <= ?
        ORDER BY COALESCE(offer_checked_at, '') ASC, last_seen_at DESC
        """,
        (tier1_threshold_cents, now_iso),
        total_limit if tier1_only else tier1_limit,
        keep=is_computer_product,
    )
    if tier1_only:
        return selected[:total_limit]

    # Tier 2: the rest of the protected lane — computers at or above the
    # big-ticket floor but below the Tier-1 floor. Tier 1's sub-cap above
    # guarantees these slots exist even when Tier 1 is fully due.
    await add_query(
        f"""
        SELECT {columns}
        FROM {PRODUCT_TABLE}
        WHERE sku <> ''
          AND catalog_entry_id <> ''
          AND offer_checked_at IS NOT NULL
          AND MAX(
                COALESCE(current_price_cents, 0),
                COALESCE(reference_price_cents, 0)
              ) >= ?
          AND MAX(
                COALESCE(current_price_cents, 0),
                COALESCE(reference_price_cents, 0)
              ) < ?
          AND offer_next_check_at <= ?
        ORDER BY COALESCE(offer_checked_at, '') ASC, last_seen_at DESC
        """,
        (threshold_cents, tier1_threshold_cents, now_iso),
        protected_limit - len(selected),
        keep=is_computer_product,
    )

    remaining = total_limit - len(selected)
    await add_query(
        f"""
        SELECT {columns}
        FROM {PRODUCT_TABLE}
        WHERE sku <> ''
          AND catalog_entry_id <> ''
          AND offer_checked_at IS NULL
        ORDER BY last_seen_at DESC
        """,
        (),
        remaining,
        keep=lambda product: not is_service_plan_product(product),
    )

    remaining = total_limit - len(selected)
    await add_query(
        f"""
        SELECT {columns}
        FROM {PRODUCT_TABLE}
        WHERE sku <> ''
          AND catalog_entry_id <> ''
          AND offer_next_check_at <= ?
        ORDER BY COALESCE(offer_checked_at, '') ASC, last_seen_at DESC
        """,
        (now_iso,),
        remaining,
        keep=lambda product: not is_service_plan_product(product),
    )
    return selected[:total_limit]


async def reschedule_products(
    db: Any,
    *,
    product_keys: Iterable[str],
    delay: timedelta,
    now: datetime | None = None,
) -> None:
    keys = tuple(dict.fromkeys(str(key) for key in product_keys if str(key)))
    if not keys:
        return
    conn = db.require_conn()
    next_check_at = (_utc(now) + delay).isoformat()
    for product_key in keys:
        await conn.execute(
            f"UPDATE {PRODUCT_TABLE} SET offer_next_check_at = ? WHERE product_key = ?",
            (next_check_at, product_key),
        )
    await conn.commit()


def _observed_value(product: CatalogProduct, offer: HPPriceOffer) -> float:
    """The best trusted value signal for a product from one observation:
    the highest of the exact current price, the structured MSRP, and the
    retained exact price history."""

    return max(
        float(offer.current_price),
        float(offer.msrp_price or 0.0),
        float(product.previous_current_price or 0.0),
        float(product.previous_reference_price or 0.0),
    )


def is_big_ticket_product(
    product: CatalogProduct,
    offer: HPPriceOffer,
    *,
    minimum_reference_price: float,
) -> bool:
    if is_service_plan_product(product):
        return False
    return _observed_value(product, offer) >= float(minimum_reference_price)


def is_big_ticket_price_error(
    product: CatalogProduct,
    offer: HPPriceOffer,
    *,
    minimum_reference_price: float,
    minimum_discount_percent: int,
) -> bool:
    if is_service_plan_product(product):
        return False
    reference = best_price_error_reference(product, offer)
    if reference is None or reference < float(minimum_reference_price):
        return False
    if offer.in_stock is False or offer.can_add_to_cart is False:
        return False
    discount = (reference - float(offer.current_price)) / reference * 100.0
    return discount >= max(1, int(minimum_discount_percent))


def best_price_error_reference(
    product: CatalogProduct,
    offer: HPPriceOffer,
) -> float | None:
    current = float(offer.current_price)
    references = [
        float(value)
        for value in (
            offer.msrp_price,
            product.previous_current_price,
            product.previous_reference_price,
        )
        if value is not None and float(value) > current
    ]
    return max(references) if references else None


def _catalog_product(row: Any) -> CatalogProduct:
    return CatalogProduct(
        product_key=str(_row_get(row, "product_key", 0) or ""),
        product_url=str(_row_get(row, "product_url", 1) or ""),
        sku=str(_row_get(row, "sku", 2) or ""),
        catalog_entry_id=str(_row_get(row, "catalog_entry_id", 3) or ""),
        title=str(_row_get(row, "title", 4) or ""),
        image_url=str(_row_get(row, "image_url", 5) or ""),
        previous_current_price=_from_cents(_row_get(row, "current_price_cents", 6)),
        previous_reference_price=_from_cents(_row_get(row, "reference_price_cents", 7)),
        previous_in_stock=_db_bool(_row_get(row, "in_stock", 8)),
    )


def _row_get(row: Any, key: str, index: int) -> Any:
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        try:
            return row[index]
        except (TypeError, IndexError):
            return None


def _from_cents(value: Any) -> float | None:
    try:
        cents = int(value)
    except (TypeError, ValueError):
        return None
    return round(cents / 100.0, 2)


def _db_bool(value: Any) -> bool | None:
    if value is None:
        return None
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return None


def _utc(value: datetime | None) -> datetime:
    resolved = value or datetime.now(timezone.utc)
    if resolved.tzinfo is None:
        return resolved.replace(tzinfo=timezone.utc)
    return resolved.astimezone(timezone.utc)
