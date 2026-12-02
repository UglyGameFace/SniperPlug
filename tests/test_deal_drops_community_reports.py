"""Cog-level Tier A / Tier B behaviour for deal-post intake.

A verified markdown stays Tier A (proven formatting, watchlist only).
An unconfirmed claim with a price becomes Tier B: the community-reported
label is rendered, the fanout runs, and the item is watchlisted.
Fixture-based only — verification, fanout, and watchlist are stubbed.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sniperplug.cogs.deal_drops_intake import (
    DealDropsIntakeCog,
    DealDropsIntakeConfig,
)
from sniperplug.models.candidate import SourceCandidate
from sniperplug.providers.base import ProviderStatus
from sniperplug.providers.registry import provider_registry
from sniperplug.services.walmart_exact_verification_queue import (
    SingleExactVerification,
)

DROPS_CHANNEL_ID = 123456789
CANON_ID = "17976814651"
CANON_URL = f"https://www.walmart.com/ip/{CANON_ID}"
CANON_POST = (
    f"$15.00 FOR CANON IMAGECLASS COLOR LASER PRINTER open-box "
    f"{CANON_URL} Same model costs $229"
)


class FakeMessage:
    def __init__(self, content: str) -> None:
        self.content = content
        self.channel = SimpleNamespace(id=DROPS_CHANNEL_ID)
        self.author = SimpleNamespace(bot=False, id=111, display_name="Member One")
        self.replies: list[dict] = []

    async def reply(self, content: str, **kwargs) -> None:
        self.replies.append({"content": content, **kwargs})


class FakeBot:
    def __init__(self) -> None:
        self.intents = SimpleNamespace(message_content=True)
        self.user = SimpleNamespace(id=999)
        self.db = object()  # non-None: watchlist/fanout paths engage


class FakeProvider:
    async def healthcheck(self):
        return SimpleNamespace(status=ProviderStatus.READY)


def _candidate(current: float, reference: float | None = 329.99):
    return SourceCandidate(
        source_key="walmart",
        retailer="walmart",
        title="Canon imageCLASS LBP646Cdw Wireless Color Laser Printer",
        product_url=CANON_URL,
        api_current_price=current,
        api_reference_price=reference,
    )


class VerifyStub:
    def __init__(self, result: SingleExactVerification) -> None:
        self.result = result
        self.calls: list[str] = []

    async def __call__(self, db, provider, item_id, *, min_discount):
        self.calls.append(item_id)
        return self.result


def _wire(monkeypatch, result: SingleExactVerification):
    import sniperplug.cogs.deal_drops_intake as intake

    stub = VerifyStub(result)
    monkeypatch.setattr(intake, "verify_single_exact_item", stub)
    monkeypatch.setattr(provider_registry, "get", lambda key: FakeProvider())
    watchlist_calls: list[dict] = []

    async def fake_watchlist(db, **kwargs):
        watchlist_calls.append(kwargs)
        return True

    fanout_calls: list[dict] = []

    async def fake_fanout(bot, db, **kwargs):
        fanout_calls.append(kwargs)
        return [1514374173517152418]

    monkeypatch.setattr(intake, "add_to_watchlist", fake_watchlist)
    monkeypatch.setattr(intake, "fanout_community_report", fake_fanout)
    cog = DealDropsIntakeCog(
        FakeBot(),
        DealDropsIntakeConfig(enabled=True, channel_id=DROPS_CHANNEL_ID),
    )
    return cog, stub, watchlist_calls, fanout_calls


@pytest.mark.asyncio
async def test_unconfirmed_instore_claim_is_tier_b(monkeypatch) -> None:
    result = SingleExactVerification(
        item_id=CANON_ID,
        candidate=_candidate(249.0),
        classification="verified_under_threshold",
        status="verified",
        enqueued=True,
    )
    cog, stub, watchlist_calls, fanout_calls = _wire(monkeypatch, result)
    message = FakeMessage(CANON_POST)
    await cog.on_message(message)
    assert stub.calls == [CANON_ID]
    assert len(watchlist_calls) == 1
    assert watchlist_calls[0]["claimed_price_cents"] == 1500
    assert watchlist_calls[0]["claim_type"] == "in_store"
    assert len(fanout_calls) == 1
    text = fanout_calls[0]["text"]
    assert text.startswith("⚠️ **Community-reported — not verified by SniperPlug**")
    assert "claimed $15.00 in-store at Walmart" in text
    assert "(reported by Member One)" in text
    assert "Online price right now: $249.00." in text
    assert "not a proven deal" in text
    reply = message.replies[0]["content"]
    assert "Posted as community-reported (unverified) to 1 server(s)." in reply
    assert "✅" not in reply


@pytest.mark.asyncio
async def test_verified_markdown_stays_tier_a(monkeypatch) -> None:
    result = SingleExactVerification(
        item_id=CANON_ID,
        candidate=_candidate(15.0),
        classification="verified_markdown",
        status="verified",
        enqueued=True,
    )
    cog, stub, watchlist_calls, fanout_calls = _wire(monkeypatch, result)
    message = FakeMessage(CANON_POST)
    await cog.on_message(message)
    assert fanout_calls == []
    assert len(watchlist_calls) == 1
    reply = message.replies[0]["content"]
    assert "✅" in reply
    assert "verified markdown" in reply
    assert "Community-reported" not in reply


@pytest.mark.asyncio
async def test_claim_without_price_is_not_tier_b(monkeypatch) -> None:
    result = SingleExactVerification(
        item_id=CANON_ID,
        candidate=_candidate(249.0),
        classification="verified_under_threshold",
        status="verified",
        enqueued=True,
    )
    cog, stub, watchlist_calls, fanout_calls = _wire(monkeypatch, result)
    message = FakeMessage(f"check this {CANON_URL}")
    await cog.on_message(message)
    assert fanout_calls == []
    assert watchlist_calls == []
