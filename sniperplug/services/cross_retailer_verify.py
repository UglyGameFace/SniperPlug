from __future__ import annotations

"""Live cross-retailer price verification for the public deal lane.

Owner-approved design (2026-12-12): a public post from the global catalog
autoscan lane counts as VERIFIED when either the existing structured proof
holds OR another tracked retailer genuinely sells the same product for
more right now, proven by a REAL search of that retailer's catalog at post
time. Stored/local rows never count as the check — they may only nominate
an HP SKU whose price is then re-fetched live.

Lanes in this build (Target + HP only, per owner decision):

* Target — Redsky public search API (the endpoint target.com itself
  polls). Target does not index UPC strings and its product pages expose
  no UPC, so this lane's sequence collapses to model-then-name search with
  deep pagination, and its proof grade is ``name_model`` — never UPC
  grade. Matching is strict: brand agreement plus every distinctive
  model/spec pattern from the card title must appear in the candidate
  title; family noise (sibling models in the same line) never matches.
* HP — no search exists on hp.com. The lane only re-fetches the live
  price of an already-known HP part number (HP / HyperX cards whose model
  is an HP SKU found in the HP watcher catalog), via the HP watcher's own
  price-endpoint machinery. Proof grade is ``sku``.

Home Depot is deliberately absent (its direct lane is blocked from the
bot's container; a proxy is a separate owner decision) and SerpApi is
absent (account quota exhausted). Amazon is out entirely by owner rule.

Everything here is best-effort: any error or timeout returns no proof and
posting proceeds unchanged, exactly like the fanout-health bookkeeping.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from sniperplug.services.public_deal_quality import attr_value, current_price


log = logging.getLogger("sniperplug.cross_retailer")

PROOF_TABLE = "cross_retailer_proofs"

TARGET_REDSKY_URL = "https://redsky.target.com/redsky_aggregations/v1/web/plp_search_v2"
# Static public key embedded in Target's own web JS (it is not a secret and
# not the owner's credential); overridable by env if Target rotates it.
TARGET_REDSKY_KEY_DEFAULT = "9f36aeafbe60771e321a7cc95a78140772ab3e96"
TARGET_PAGE_SIZE = 24
TARGET_MAX_PAGES = 5
TARGET_STORE_ID = "3991"

CHECK_TIMEOUT_SECONDS = 25.0
TARGET_REQUEST_TIMEOUT_SECONDS = 6.0

GRADE_NAME_MODEL = "name_model"
GRADE_SKU = "sku"

OUTCOME_PROOF = "proof"
OUTCOME_NO_MATCH = "searched_no_match"
OUTCOME_NOT_SEARCHED = "not_searched"
OUTCOME_ERROR = "error"
OUTCOME_SKIPPED = "skipped"

HP_BRAND_TERMS = ("hp", "hewlett", "hyperx")
_HP_PART_PATTERN = re.compile(r"\b[A-Za-z]{1,3}\d{3,5}[A-Za-z]{0,2}\b")
_ACCESSORY_PHRASES = (
    "compatible with",
    "replacement for",
    "band for",
    "strap for",
    "case for",
    "cover for",
    "protector for",
    "charger for",
    "fits fitbit",
    "fits apple",
)
_STOP_TOKENS = {
    "the", "a", "an", "and", "or", "for", "with", "in", "of", "new", "by",
    "walmart", "exclusive", "only", "online", "edition", "series",
}


@dataclass(frozen=True)
class CrossRetailerProof:
    twin_retailer: str  # "target" | "hp"
    match_grade: str  # GRADE_NAME_MODEL | GRADE_SKU
    matched_identifier: str  # TCIN (Target) or HP SKU
    card_price_cents: int
    twin_price_cents: int
    twin_product_url: str = ""
    queries_used: str = ""
    results_total: int = 0
    pages_scanned: int = 0
    retailer: str = "walmart"

    @property
    def card_price(self) -> float:
        return self.card_price_cents / 100.0

    @property
    def twin_price(self) -> float:
        return self.twin_price_cents / 100.0

    @property
    def savings(self) -> float:
        return self.twin_price - self.card_price

    @property
    def retailer_display(self) -> str:
        return "HP.com" if self.twin_retailer == "hp" else "Target"

    def comparison_line(self) -> str:
        return (
            f"Also checked: ${self.twin_price:,.2f} at {self.retailer_display} "
            f"right now — ${self.savings:,.2f} more than here"
        )


@dataclass(frozen=True)
class CrossRetailerCheck:
    outcome: str
    proof: CrossRetailerProof | None = None
    detail: str = ""
    lanes: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Card field extraction
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def card_title(card: Any) -> str:
    deal = getattr(card, "deal", None)
    candidate = getattr(card, "candidate", None)
    for value in (
        getattr(deal, "title", None),
        getattr(candidate, "title", None),
        getattr(card, "label", None),
    ):
        if _text(value):
            return _text(value)
    embed = getattr(card, "embed", None)
    return _text(getattr(embed, "title", ""))


def card_brand(card: Any) -> str:
    deal = getattr(card, "deal", None)
    candidate = getattr(card, "candidate", None)
    for value in (
        attr_value(card, "brand", "brand_name", "brandName"),
        getattr(deal, "brand", None),
        getattr(candidate, "brand", None),
    ):
        if _text(value):
            return _text(value)
    return ""


def card_model(card: Any) -> str:
    deal = getattr(card, "deal", None)
    candidate = getattr(card, "candidate", None)
    for value in (
        getattr(deal, "model", None),
        getattr(candidate, "model", None),
        attr_value(card, "model", "model_number", "modelNumber", "mpn", "part_number", "partNumber"),
    ):
        if _text(value):
            return _text(value)
    return ""


def card_upc(card: Any) -> str:
    deal = getattr(card, "deal", None)
    candidate = getattr(card, "candidate", None)
    for value in (
        getattr(card, "upc", None),
        getattr(deal, "upc", None),
        getattr(candidate, "upc", None),
        attr_value(card, "upc", "gtin"),
    ):
        digits = re.sub(r"\D", "", str(value or ""))
        if digits:
            return digits
    return ""


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", str(text or "").lower())


def _norm_text(text: str) -> str:
    return " " + " ".join(_tokens(text)) + " "


# ---------------------------------------------------------------------------
# Target matching (strict, fail-closed)
# ---------------------------------------------------------------------------


def distinctive_patterns(title: str, model: str = "") -> list[str]:
    """Model/spec patterns from the card title that a twin MUST carry.

    Pure numbers are paired with the preceding word ("versa 4"), because a
    bare "4" proves nothing; alphanumeric tokens carrying both letters and
    digits ("fb523", "2626-20") stand on their own. An explicit model
    string is always required verbatim (normalized).
    """

    patterns: list[str] = []

    def add(pattern: str) -> None:
        cleaned = " ".join(_tokens(pattern))
        if cleaned and cleaned not in patterns:
            patterns.append(cleaned)

    toks = _tokens(title)
    if model:
        # An explicit model string is required only when it is part of the
        # product's public name (present in the card title). Retailer
        # internal codes that never appear in the title (e.g. a Walmart
        # model code like FB523 for a Fitbit Versa 4) cannot be required —
        # no twin listing anywhere carries them.
        model_tokens = _tokens(model)
        if model_tokens and all(token in toks for token in model_tokens):
            add(model)
    for index, token in enumerate(toks):
        if any(ch.isdigit() for ch in token) and any(ch.isalpha() for ch in token):
            if len(token) >= 3 and token not in _STOP_TOKENS:
                add(token)
        elif token.isdigit() and index > 0:
            add(f"{toks[index - 1]} {token}")
    return patterns


def brand_agrees(card: Any, candidate_brand: str, candidate_title: str) -> bool:
    card_tokens = set(_tokens(card_title(card)))
    explicit_brand = card_brand(card)
    brand_tokens = _tokens(explicit_brand) or _tokens(candidate_brand)
    if candidate_brand:
        needed = _tokens(candidate_brand)
        return bool(needed) and all(token in card_tokens for token in needed)
    if explicit_brand:
        needed = _tokens(explicit_brand)
        cand_tokens = set(_tokens(candidate_title))
        return bool(needed) and all(token in cand_tokens for token in needed)
    # No brand data on either side: the card title's leading token is the
    # brand position in retail titles; it must appear in the candidate.
    toks = _tokens(card_title(card))
    return bool(toks) and toks[0] in set(_tokens(candidate_title))


def target_candidate_matches(card: Any, candidate: dict[str, Any]) -> bool:
    """Strict same-product test for one Target search result."""

    cand_title = _text(candidate.get("title"))
    if not cand_title:
        return False
    lowered = cand_title.lower()
    if any(phrase in lowered for phrase in _ACCESSORY_PHRASES):
        return False
    price = candidate.get("price")
    if price is None or float(price) <= 0:
        return False
    if not brand_agrees(card, _text(candidate.get("brand")), cand_title):
        return False
    cand_norm = _norm_text(cand_title)
    for pattern in distinctive_patterns(card_title(card), card_model(card)):
        if f" {pattern} " not in cand_norm:
            return False
    return True


# ---------------------------------------------------------------------------
# Target search (Redsky)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetPage:
    products: tuple[dict[str, Any], ...]
    total_results: int
    total_pages: int


def parse_target_page(payload: dict[str, Any]) -> TargetPage:
    search = ((payload or {}).get("data") or {}).get("search") or {}
    products: list[dict[str, Any]] = []
    for raw in search.get("products") or []:
        if not isinstance(raw, dict):
            continue
        item = raw.get("item") or {}
        description = item.get("product_description") or {}
        price_block = raw.get("price") or {}
        price = price_block.get("current_retail") or price_block.get("reg_retail")
        enrichment = item.get("enrichment") or {}
        brand = (item.get("primary_brand") or {}).get("name") or ""
        products.append(
            {
                "tcin": str(raw.get("tcin") or ""),
                "title": _text(description.get("title")),
                "brand": _text(brand),
                "price": float(price) if price else None,
                "url": _text(enrichment.get("buy_url")),
            }
        )
    metadata = ((search.get("search_response") or {}).get("metadata")) or {}
    total = int(metadata.get("total_results") or len(products))
    pages = int(metadata.get("total_pages") or (1 if products else 0))
    return TargetPage(products=tuple(products), total_results=total, total_pages=pages)


async def _default_target_fetch_page(keyword: str, offset: int) -> TargetPage:
    import os
    from urllib.parse import quote_plus

    # curl_cffi with a browser fingerprint, the same transport the HP
    # watcher uses: plain aiohttp TLS to retailer edges is unreliable from
    # the bot's egress (measured live 2026-12-12: aiohttp SSL record-layer
    # failure to Redsky while curl_cffi returned 200 with the same query).
    from curl_cffi.requests import AsyncSession

    key = os.getenv("TARGET_REDSKY_KEY", "").strip() or TARGET_REDSKY_KEY_DEFAULT
    page_path = quote_plus(f"/s/{keyword}")
    url = (
        f"{TARGET_REDSKY_URL}?key={key}&channel=WEB&count={TARGET_PAGE_SIZE}"
        f"&default_purchasability_filter=false&keyword={quote_plus(keyword)}"
        f"&offset={offset}&page={page_path}&platform=desktop"
        f"&pricing_store_id={TARGET_STORE_ID}&store_id={TARGET_STORE_ID}"
        f"&visitor_id=sniperplug-cross-retailer"
    )
    async with AsyncSession(impersonate="chrome") as session:
        response = await session.get(url, timeout=TARGET_REQUEST_TIMEOUT_SECONDS)
    if response.status_code != 200:
        raise RuntimeError(f"Target search returned HTTP {response.status_code}")
    return parse_target_page(response.json())


async def _search_target(
    card: Any,
    *,
    fetch_page: Callable[[str, int], Awaitable[TargetPage]],
) -> CrossRetailerCheck:
    """UPC -> model -> name sequence against Target's live catalog.

    Target does not index UPC strings (probe, 2026-12-12), so the UPC and
    model steps are still issued and recorded, and the name step paginates
    deeply. A strict match on any step ends the search.
    """

    price = current_price(card)
    if price is None:
        return CrossRetailerCheck(OUTCOME_SKIPPED, detail="card has no current price", lanes=("target",))
    queries: list[str] = []
    pages_scanned = 0
    results_total = 0

    steps: list[tuple[str, str]] = []
    upc = card_upc(card)
    if upc:
        steps.append(("upc", upc))
    model = card_model(card)
    if model:
        steps.append(("model", model))
    title = card_title(card)
    if title:
        steps.append(("name", title))
    if not steps:
        return CrossRetailerCheck(OUTCOME_NOT_SEARCHED, detail="card carries no identifier or title to search", lanes=("target",))

    for step_name, keyword in steps:
        offset = 0
        step_pages = 0
        while step_pages < TARGET_MAX_PAGES:
            page = await fetch_page(keyword, offset)
            queries.append(f"{step_name}:{keyword}@{offset}")
            pages_scanned += 1
            step_pages += 1
            results_total = page.total_results
            for candidate in page.products:
                if target_candidate_matches(card, candidate):
                    twin = float(candidate["price"])
                    if twin > price:
                        proof = CrossRetailerProof(
                            twin_retailer="target",
                            match_grade=GRADE_NAME_MODEL,
                            matched_identifier=str(candidate.get("tcin") or ""),
                            card_price_cents=round(price * 100),
                            twin_price_cents=round(twin * 100),
                            twin_product_url=str(candidate.get("url") or ""),
                            queries_used="; ".join(queries),
                            results_total=results_total,
                            pages_scanned=pages_scanned,
                        )
                        return CrossRetailerCheck(OUTCOME_PROOF, proof=proof, detail="strict name/model match with higher live Target price", lanes=("target",))
                    return CrossRetailerCheck(
                        OUTCOME_NO_MATCH,
                        detail=f"same product found at Target at ${twin:,.2f}, not above the card price",
                        lanes=("target",),
                    )
            if not page.products or offset + TARGET_PAGE_SIZE >= page.total_results:
                break
            offset += TARGET_PAGE_SIZE
    return CrossRetailerCheck(
        OUTCOME_NO_MATCH,
        detail=f"deep scan of {pages_scanned} page(s), {results_total} result(s) on final step, no strict match",
        lanes=("target",),
    )


# ---------------------------------------------------------------------------
# HP lane (known-SKU live price refetch; no search exists)
# ---------------------------------------------------------------------------


def hp_part_candidates(card: Any) -> list[str]:
    """HP part numbers a card plausibly carries (HP / HyperX brands only)."""

    title = card_title(card)
    brand_tokens = set(_tokens(f"{card_brand(card)} {title}"))
    if not any(term in brand_tokens for term in HP_BRAND_TERMS):
        return []
    from sniperplug.hp_watcher.parser import normalize_hp_sku

    found: list[str] = []
    model = card_model(card)
    if model:
        normalized = normalize_hp_sku(model)
        if normalized:
            found.append(normalized)
    for match in _HP_PART_PATTERN.findall(title):
        normalized = normalize_hp_sku(match)
        if normalized and normalized not in found:
            found.append(normalized)
    return found


async def _default_hp_price_lookup(db: Any, sku: str) -> tuple[float, str] | None:
    """Live HP price for one known SKU, via the watcher's own machinery.

    The stored catalog row only nominates the SKU -> catalog entry ID; the
    price itself is re-fetched from HP's price endpoint at check time.
    """

    if db is None:
        return None
    from sniperplug.hp_watcher.client import HPStoreClient
    from sniperplug.hp_watcher.config import HPWatcherSettings
    from sniperplug.hp_watcher.parser import (
        normalize_hp_sku,
        parse_hp_services_price_response,
    )
    from sniperplug.hp_watcher.storage import PRODUCT_TABLE, ensure_hp_watcher_tables

    await ensure_hp_watcher_tables(db)
    conn = db.require_conn()
    cursor = await conn.execute(
        f"SELECT catalog_entry_id, product_url FROM {PRODUCT_TABLE} "
        "WHERE UPPER(sku) = UPPER(?) AND catalog_entry_id <> '' LIMIT 1",
        (sku,),
    )
    row = await cursor.fetchone()
    if row is None:
        return None
    try:
        entry_id = str(row["catalog_entry_id"] or "")
        product_url = str(row["product_url"] or "")
    except Exception:
        entry_id = str(row[0] or "")
        product_url = str(row[1] or "")
    if not entry_id:
        return None

    settings = HPWatcherSettings.from_env()
    async with HPStoreClient(settings) as client:
        document = await client.fetch_price_batch([entry_id])
    offers = await asyncio.to_thread(
        parse_hp_services_price_response,
        document.text,
        expected_products={entry_id: sku},
    )
    wanted = normalize_hp_sku(sku)
    for offer in offers:
        if normalize_hp_sku(offer.sku) == wanted or normalize_hp_sku(offer.part_number) == wanted:
            return float(offer.current_price), product_url
    return None


async def _check_hp(
    card: Any,
    *,
    db: Any,
    hp_price_lookup: Callable[[Any, str], Awaitable[tuple[float, str] | None]],
) -> CrossRetailerCheck:
    price = current_price(card)
    if price is None:
        return CrossRetailerCheck(OUTCOME_SKIPPED, detail="card has no current price", lanes=("hp",))
    parts = hp_part_candidates(card)
    if not parts:
        return CrossRetailerCheck(OUTCOME_SKIPPED, detail="not an HP/HyperX card with a part number", lanes=("hp",))
    for part in parts:
        result = await hp_price_lookup(db, part)
        if result is None:
            continue
        twin, product_url = result
        if twin > price:
            proof = CrossRetailerProof(
                twin_retailer="hp",
                match_grade=GRADE_SKU,
                matched_identifier=part,
                card_price_cents=round(price * 100),
                twin_price_cents=round(twin * 100),
                twin_product_url=product_url or "",
                queries_used=f"sku:{part}",
                results_total=1,
                pages_scanned=0,
            )
            return CrossRetailerCheck(OUTCOME_PROOF, proof=proof, detail="known HP SKU re-fetched live above the card price", lanes=("hp",))
        return CrossRetailerCheck(
            OUTCOME_NO_MATCH,
            detail=f"HP SKU {part} re-fetched live at ${twin:,.2f}, not above the card price",
            lanes=("hp",),
        )
    return CrossRetailerCheck(OUTCOME_NOT_SEARCHED, detail="HP part number not in the HP watcher catalog", lanes=("hp",))


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


async def run_cross_retailer_check(
    db: Any,
    card: Any,
    *,
    target_fetch_page: Callable[[str, int], Awaitable[TargetPage]] | None = None,
    hp_price_lookup: Callable[[Any, str], Awaitable[tuple[float, str] | None]] | None = None,
) -> CrossRetailerCheck:
    """Run both lanes; the first proof wins. Never raises."""

    try:
        try:
            hp_check = await _check_hp(
                card,
                db=db,
                hp_price_lookup=hp_price_lookup or _default_hp_price_lookup,
            )
        except Exception as exc:  # noqa: BLE001 - one lane's failure must not kill the other
            hp_check = CrossRetailerCheck(OUTCOME_ERROR, detail=f"hp lane: {str(exc)[:160]}", lanes=("hp",))
        if hp_check.outcome == OUTCOME_PROOF:
            log.info("cross-retailer check outcome=proof lane=hp detail=%s", hp_check.detail)
            return hp_check
        try:
            target_check = await _search_target(
                card,
                fetch_page=target_fetch_page or _default_target_fetch_page,
            )
        except Exception as exc:  # noqa: BLE001
            target_check = CrossRetailerCheck(OUTCOME_ERROR, detail=f"target lane: {str(exc)[:160]}", lanes=("target",))
        lanes = ("hp", "target")
        if target_check.outcome == OUTCOME_PROOF:
            log.info("cross-retailer check outcome=proof lane=target detail=%s", target_check.detail)
            return CrossRetailerCheck(OUTCOME_PROOF, proof=target_check.proof, detail=target_check.detail, lanes=lanes)
        # Prefer the most informative non-proof outcome: a real search that
        # found nothing outranks a lane that could not run at all.
        for candidate in (target_check, hp_check):
            if candidate.outcome == OUTCOME_NO_MATCH:
                log.info("cross-retailer check outcome=searched_no_match detail=%s", candidate.detail)
                return CrossRetailerCheck(OUTCOME_NO_MATCH, detail=candidate.detail, lanes=lanes)
        for candidate in (target_check, hp_check):
            if candidate.outcome == OUTCOME_NOT_SEARCHED:
                log.info("cross-retailer check outcome=not_searched detail=%s", candidate.detail)
                return CrossRetailerCheck(OUTCOME_NOT_SEARCHED, detail=candidate.detail, lanes=lanes)
        if target_check.outcome == OUTCOME_ERROR and hp_check.outcome == OUTCOME_ERROR:
            detail = target_check.detail or hp_check.detail
            log.info("cross-retailer check outcome=error detail=%s", detail)
            return CrossRetailerCheck(OUTCOME_ERROR, detail=detail, lanes=lanes)
        detail = target_check.detail or hp_check.detail
        log.info("cross-retailer check outcome=skipped detail=%s", detail)
        return CrossRetailerCheck(OUTCOME_SKIPPED, detail=detail, lanes=lanes)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - best-effort by contract
        log.info("cross-retailer check outcome=error error=%s", str(exc)[:200])
        return CrossRetailerCheck(OUTCOME_ERROR, detail=str(exc)[:200])


async def cross_retailer_proof(
    db: Any,
    card: Any,
    *,
    timeout: float = CHECK_TIMEOUT_SECONDS,
    target_fetch_page: Callable[[str, int], Awaitable[TargetPage]] | None = None,
    hp_price_lookup: Callable[[Any, str], Awaitable[tuple[float, str] | None]] | None = None,
) -> CrossRetailerProof | None:
    """A live cross-retailer proof for ``card``, or None. Never raises."""

    try:
        check = await asyncio.wait_for(
            run_cross_retailer_check(
                db,
                card,
                target_fetch_page=target_fetch_page,
                hp_price_lookup=hp_price_lookup,
            ),
            timeout=max(1.0, float(timeout)),
        )
    except asyncio.TimeoutError:
        log.info("cross-retailer check outcome=error error=timeout after %.1fs", timeout)
        return None
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - best-effort by contract
        log.info("cross-retailer check outcome=error error=%s", str(exc)[:200])
        return None
    return check.proof


# ---------------------------------------------------------------------------
# Proof storage + card application
# ---------------------------------------------------------------------------


async def ensure_cross_retailer_proof_table(db: Any) -> None:
    conn = db.require_conn()
    await conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {PROOF_TABLE} (
            deal_key TEXT NOT NULL,
            retailer TEXT NOT NULL,
            twin_retailer TEXT NOT NULL,
            match_grade TEXT NOT NULL,
            matched_identifier TEXT NOT NULL DEFAULT '',
            card_price_cents INTEGER NOT NULL,
            twin_price_cents INTEGER NOT NULL,
            twin_product_url TEXT NOT NULL DEFAULT '',
            queries_used TEXT NOT NULL DEFAULT '',
            results_total INTEGER NOT NULL DEFAULT 0,
            pages_scanned INTEGER NOT NULL DEFAULT 0,
            proof_created_at TEXT NOT NULL
        )
        """
    )
    await conn.commit()


async def record_cross_retailer_proof(db: Any, *, deal_key: str, proof: CrossRetailerProof) -> None:
    """Persist one proof that was actually used on a post (audit receipt)."""

    await ensure_cross_retailer_proof_table(db)
    conn = db.require_conn()
    await conn.execute(
        f"""
        INSERT INTO {PROOF_TABLE} (
            deal_key, retailer, twin_retailer, match_grade, matched_identifier,
            card_price_cents, twin_price_cents, twin_product_url, queries_used,
            results_total, pages_scanned, proof_created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(deal_key or ""),
            proof.retailer,
            proof.twin_retailer,
            proof.match_grade,
            proof.matched_identifier,
            proof.card_price_cents,
            proof.twin_price_cents,
            proof.twin_product_url,
            proof.queries_used,
            proof.results_total,
            proof.pages_scanned,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    await conn.commit()


CROSS_RETAILER_FIELD = "🔎 Cross-retailer check"


def apply_cross_retailer_proof(card: Any, proof: CrossRetailerProof) -> None:
    """Attach a proof to a card and add the one comparison line to its embed."""

    setattr(card, "cross_retailer_proof", proof)
    embed = getattr(card, "embed", None)
    if embed is None:
        return
    try:
        import discord

        if not isinstance(embed, discord.Embed):
            return
    except Exception:
        return
    if any(str(f.name or "") == CROSS_RETAILER_FIELD for f in embed.fields):
        return
    if len(embed.fields) >= 25:
        return
    embed.add_field(name=CROSS_RETAILER_FIELD, value=proof.comparison_line(), inline=False)


def card_cross_retailer_proof(card: Any) -> CrossRetailerProof | None:
    proof = getattr(card, "cross_retailer_proof", None)
    if isinstance(proof, CrossRetailerProof):
        price = current_price(card)
        if price is not None and proof.twin_price > price:
            return proof
    return None
