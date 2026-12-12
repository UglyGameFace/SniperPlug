"""Cross-retailer verification — Target + HP lanes (owner-approved, 2026-12-12).

Rules under test: verification fires only on a genuine same-product
listing found by a real search at post time; Target proof is name/model
grade (brand agreement + every distinctive model/spec pattern), HP proof
is a known-SKU live refetch; a twin price at or below the card price is
not a proof; the PR #404 value bar runs first and is never rescued.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import discord
import pytest

from sniperplug.cogs.deal_scanner import DealCard
from sniperplug.services import cross_retailer_verify as crv
from sniperplug.services import public_deal_quality as quality


GLOBAL_LABEL = quality.PUBLIC_VALUE_BAR_SOURCE_LABEL


def run(coro):
    return asyncio.run(coro)


def make_card(title: str, *, current: float, reference: float | None = None, model: str = "", upc: str = "", brand: str = "") -> DealCard:
    reference = reference if reference is not None else current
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
        api_reference_price=reference if reference > current else None,
        api_discount_percent=discount,
        direct_product_url="https://www.walmart.com/ip/123456",
        variant_attributes={"dealLane": quality.LANE_VERIFIED_MARKDOWN, **({"brand": brand} if brand else {})},
    )
    card.current_price = current
    card.deal = SimpleNamespace(title=title, model=model or None, upc=upc or None)
    card.upc = upc or None
    return card


def target_product(tcin: str, title: str, brand: str, price: float) -> dict:
    return {"tcin": tcin, "title": title, "brand": brand, "price": price, "url": f"https://www.target.com/p/-/A-{tcin}"}


def fetch_from(pages: dict[str, list[dict]], *, total: int | None = None):
    """Fake Redsky page fetcher keyed by keyword; one page per keyword."""

    async def fetch(keyword: str, offset: int) -> crv.TargetPage:
        if offset > 0:
            return crv.TargetPage(products=(), total_results=total or 0, total_pages=1)
        products = tuple(pages.get(keyword, ()))
        return crv.TargetPage(
            products=products,
            total_results=total if total is not None else len(products),
            total_pages=1,
        )

    return fetch


FITBIT_TITLE = "Fitbit Versa 4 Fitness Smartwatch"


def fitbit_card() -> DealCard:
    return make_card(FITBIT_TITLE, current=119.95, reference=199.95, model="FB523", upc="810073611474")


# --- Target matcher -------------------------------------------------------


def test_target_fitbit_same_price_is_not_a_proof() -> None:
    card = fitbit_card()
    fetch = fetch_from(
        {
            FITBIT_TITLE: [
                target_product("87154297", "Fitbit Versa 4 Smartwatch - Graphite Aluminum with Black Band", "Fitbit", 119.95),
            ]
        }
    )
    check = run(crv.run_cross_retailer_check(None, card, target_fetch_page=fetch, hp_price_lookup=_no_hp))
    assert check.outcome == crv.OUTCOME_NO_MATCH
    assert check.proof is None


def test_target_twin_higher_is_a_proof_with_line() -> None:
    card = make_card(FITBIT_TITLE, current=99.95, reference=199.95, model="FB523", upc="810073611474")
    fetch = fetch_from(
        {
            FITBIT_TITLE: [
                target_product("87154297", "Fitbit Versa 4 Smartwatch - Graphite Aluminum with Black Band", "Fitbit", 119.95),
            ]
        }
    )
    proof = run(crv.cross_retailer_proof(None, card, target_fetch_page=fetch, hp_price_lookup=_no_hp))
    assert proof is not None
    assert proof.twin_retailer == "target"
    assert proof.match_grade == crv.GRADE_NAME_MODEL
    assert proof.matched_identifier == "87154297"
    assert proof.twin_price == 119.95
    assert "Also checked: $119.95 at Target right now — $20.00 more than here" in proof.comparison_line()


def test_target_family_noise_never_matches() -> None:
    card = fitbit_card()
    fetch = fetch_from(
        {
            FITBIT_TITLE: [
                target_product("1", "Fitbit Versa 3 Smartwatch - Black", "Fitbit", 149.95),
                target_product("2", "Fitbit Sense 2 Smartwatch - Shadow Grey", "Fitbit", 199.95),
                target_product("3", "Sport Band for Fitbit Versa 4 - Black", "Fitbit", 29.95),
            ]
        }
    )
    check = run(crv.run_cross_retailer_check(None, card, target_fetch_page=fetch, hp_price_lookup=_no_hp))
    assert check.outcome == crv.OUTCOME_NO_MATCH
    assert check.proof is None


def test_target_deep_scan_negative_pages_through_results() -> None:
    card = fitbit_card()
    seen_offsets: list[int] = []

    async def fetch(keyword: str, offset: int) -> crv.TargetPage:
        if keyword != FITBIT_TITLE:
            return crv.TargetPage(products=(), total_results=0, total_pages=0)
        seen_offsets.append(offset)
        return crv.TargetPage(
            products=(target_product("9", "Fitbit Inspire 3 Activity Tracker", "Fitbit", 69.95),),
            total_results=120,
            total_pages=5,
        )

    check = run(crv.run_cross_retailer_check(None, card, target_fetch_page=fetch, hp_price_lookup=_no_hp))
    assert check.outcome == crv.OUTCOME_NO_MATCH
    assert seen_offsets == [0, 24, 48, 72, 96]


# --- HP lane --------------------------------------------------------------


async def _no_hp(db, sku):  # noqa: ANN001, ANN202
    return None


def test_hp_sku_refetch_above_card_price_is_a_proof() -> None:
    card = make_card("HP CE980A Toner Collection Unit", current=27.19, reference=54.99, model="CE980A", brand="HP")

    async def lookup(db, sku):  # noqa: ANN001, ANN202
        assert sku == "CE980A"
        return 33.99, "https://www.hp.com/us-en/shop/pdp/hp-toner-collection-unit-ce980a"

    proof = run(crv.cross_retailer_proof(None, card, hp_price_lookup=lookup, target_fetch_page=fetch_from({})))
    assert proof is not None
    assert proof.twin_retailer == "hp"
    assert proof.match_grade == crv.GRADE_SKU
    assert proof.matched_identifier == "CE980A"
    assert "Also checked: $33.99 at HP.com right now — $6.80 more than here" in proof.comparison_line()


def test_hp_lane_does_not_run_for_non_hp_products() -> None:
    card = fitbit_card()
    called: list[str] = []

    async def lookup(db, sku):  # noqa: ANN001, ANN202
        called.append(sku)
        return 999.0, ""

    proof = run(crv.cross_retailer_proof(None, card, hp_price_lookup=lookup, target_fetch_page=fetch_from({})))
    assert proof is None
    assert called == []


def test_hp_refetch_failure_returns_none() -> None:
    card = make_card("HP CE980A Toner Collection Unit", current=27.19, reference=54.99, model="CE980A", brand="HP")

    async def lookup(db, sku):  # noqa: ANN001, ANN202
        raise RuntimeError("hp endpoint down")

    proof = run(crv.cross_retailer_proof(None, card, hp_price_lookup=lookup, target_fetch_page=fetch_from({})))
    assert proof is None


# --- Posting-boundary integration -----------------------------------------


class _FakeConn:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, sql, params=()):  # noqa: ANN001, ANN202
        self.statements.append(str(sql))
        return self

    async def fetchone(self):  # noqa: ANN202
        return None

    async def commit(self) -> None:
        return None


class _FakeDb:
    def __init__(self) -> None:
        self.conn = _FakeConn()

    def require_conn(self):  # noqa: ANN202
        return self.conn


def test_proof_upgrades_unverified_card_to_verified() -> None:
    # Display-only reference (MSRP text, no structured proof): the gate
    # rejects it as unverified until a cross-retailer proof is attached.
    card = make_card("Fitbit Versa 4 Fitness Smartwatch", current=99.95, reference=99.95, model="FB523")
    card.api_reference_price = None
    card.variant_attributes["referencePriceTrusted"] = "no"
    embed_text = "MSRP $199.95 list price"
    card.embed.description = embed_text
    reason = quality.public_deal_rejection_reason(card, source_label=GLOBAL_LABEL, min_discount=1, public_value_bar=False)
    assert reason in {"low_trust_reference", "display_reference_without_structured_proof"}

    proof = crv.CrossRetailerProof(
        twin_retailer="target",
        match_grade=crv.GRADE_NAME_MODEL,
        matched_identifier="87154297",
        card_price_cents=9995,
        twin_price_cents=11995,
        twin_product_url="https://www.target.com/p/-/A-87154297",
    )
    crv.apply_cross_retailer_proof(card, proof)
    assert quality.has_structured_reference_proof(card) is True
    assert any("Also checked:" in str(f.value) for f in card.embed.fields)


def test_bar_failure_never_reaches_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from sniperplug.services import public_deal_posts

    calls: list[int] = []

    async def fake_proof(db, card):  # noqa: ANN001, ANN202
        calls.append(1)
        return None

    monkeypatch.setattr(public_deal_posts, "_cross_retailer_proof_safely", fake_proof)

    toddler = make_card("Character Toddler Long Sleeve Tee", current=6.0, reference=12.97)
    reason = quality.public_deal_rejection_reason(toddler, source_label=GLOBAL_LABEL, min_discount=1, public_value_bar=True)
    assert reason == "kids_apparel_not_public"
    # The posting boundary only searches when the rejection is a proof
    # failure; a bar failure is not in that set, so no search can happen.
    assert reason not in public_deal_posts._PROOF_FAILURE_REASONS
    assert calls == []


def test_verify_service_raising_leaves_posting_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from sniperplug.services import public_deal_posts

    async def boom(db, card):  # noqa: ANN001, ANN202
        raise RuntimeError("search exploded")

    monkeypatch.setattr(
        "sniperplug.services.cross_retailer_verify.cross_retailer_proof", boom
    )
    card = fitbit_card()
    result = run(public_deal_posts._cross_retailer_proof_safely(None, card))
    assert result is None


def test_proof_storage_row_shape() -> None:
    db = _FakeDb()
    proof = crv.CrossRetailerProof(
        twin_retailer="hp",
        match_grade=crv.GRADE_SKU,
        matched_identifier="CE980A",
        card_price_cents=2719,
        twin_price_cents=3399,
        twin_product_url="https://www.hp.com/pdp/ce980a",
        queries_used="sku:CE980A",
        results_total=1,
        pages_scanned=0,
    )
    run(crv.record_cross_retailer_proof(db, deal_key="walmart:test", proof=proof))
    assert any("CREATE TABLE IF NOT EXISTS cross_retailer_proofs" in s for s in db.conn.statements)
    assert any("INSERT INTO cross_retailer_proofs" in s for s in db.conn.statements)
