"""Deal-post intake (owner-approved 2026-12-01): claim parsing, the
Tier B community-reported label, watchlist bounds, fanout gating, and
the cog's Tier A / Tier B follow-through.

Fixture-based only — no Discord connection, no live Walmart calls.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiosqlite
import pytest

from sniperplug.services.deal_post_intake import (
    COMMUNITY_REPORT_FOOTER,
    COMMUNITY_REPORT_HEADER,
    community_reports_allowed,
    extract_shortlinks,
    fanout_community_report,
    parse_deal_claim,
    render_community_report,
    set_community_reports_allowed,
)
from sniperplug.services.deal_post_watchlist import (
    add_to_watchlist,
    list_due_watchlist,
    mark_watchlist_checked,
    prune_expired_watchlist,
    watchlist_count,
)

CANON_POST = (
    "$15.00 FOR CANON IMAGECLASS COLOR LASER PRINTER "
    "Walmart has an insane deal on this open-box LBP646Cdw! "
    "Same model costs $229"
)
CANON_ID = "17976814651"
NOW = datetime(2026, 12, 1, 23, 41, tzinfo=timezone.utc)


# --- claim parsing ----------------------------------------------------------


def test_parse_missed_deal_post() -> None:
    claim = parse_deal_claim(CANON_POST, source="Profit Lounge")
    assert claim.claimed_price_cents == 1500
    assert claim.online_hint_cents == 22900
    assert claim.claim_type == "in_store"  # "open-box" marker
    assert claim.retailer == "walmart"
    assert claim.source == "Profit Lounge"


def test_parse_online_claim() -> None:
    claim = parse_deal_claim("iPhone dropped to $1.00 online at Walmart")
    assert claim.claimed_price_cents == 100
    assert claim.online_hint_cents is None
    assert claim.claim_type == "online"


def test_parse_no_price_no_claim() -> None:
    claim = parse_deal_claim("great drop, check this out")
    assert claim.claimed_price_cents is None
    assert claim.online_hint_cents is None


def test_extract_shortlinks() -> None:
    assert extract_shortlinks("deal: pl.deal/q3vOHR2?utm_source=x") == [
        "https://pl.deal/q3vOHR2?utm_source=x"
    ]
    assert extract_shortlinks("deal: https://pl.deal/q3vOHR2?utm_source=x.") == [
        "https://pl.deal/q3vOHR2?utm_source=x"
    ]
    assert extract_shortlinks("https://www.walmart.com/ip/425031866") == []


# --- Tier B label -----------------------------------------------------------


def test_community_report_label_verbatim() -> None:
    text = render_community_report(
        title="Canon imageCLASS LBP646Cdw",
        claimed_price_cents=1500,
        claim_type="in_store",
        source="Profit Lounge",
        online_price_cents=24900,
    )
    lines = text.splitlines()
    assert lines[0] == COMMUNITY_REPORT_HEADER
    assert lines[0] == "⚠️ **Community-reported — not verified by SniperPlug**"
    assert lines[1] == (
        "Canon imageCLASS LBP646Cdw — claimed $15.00 in-store at Walmart "
        "(reported by Profit Lounge). Online price right now: $249.00."
    )
    assert lines[2] == COMMUNITY_REPORT_FOOTER
    assert "verified markdown" not in text
    assert "✅" not in text


def test_community_report_unknown_online_price() -> None:
    text = render_community_report(
        title="Walmart item 123",
        claimed_price_cents=500,
        claim_type="online",
        source="",
        online_price_cents=None,
    )
    assert "Online price right now: unknown." in text
    assert "reported by a community member" in text


# --- row-shape regression -----------------------------------------------------


class DictOnlyRow:
    """Mimics the production Turso process-isolated row: name access
    works, integer indexing raises KeyError (this broke the first live
    proof — positional reads are banned in the new services)."""

    def __init__(self, data: dict) -> None:
        self._data = data

    def __getitem__(self, key):
        if isinstance(key, int):
            raise KeyError(key)
        return self._data[key]


def test_row_value_reads_dict_only_rows() -> None:
    from sniperplug.services.deal_post_intake import _row_value as intake_value
    from sniperplug.services.deal_post_watchlist import (
        _row_value as watchlist_value,
    )

    row = DictOnlyRow({"guild_id": "1001", "n": 3})
    assert intake_value(row, "guild_id", 0) == "1001"
    assert watchlist_value(row, "n", 0) == 3
    tuple_row = ("1001", 3)
    assert intake_value(tuple_row, "guild_id", 0) == "1001"
    assert watchlist_value(tuple_row, "n", 1) == 3


# --- fake DB harness ----------------------------------------------------------


class FakeDb:
    def __init__(self, conn) -> None:
        self._conn = conn

    def require_conn(self):
        return self._conn


async def _memory_db() -> FakeDb:
    conn = await aiosqlite.connect(":memory:")
    conn.row_factory = aiosqlite.Row
    return FakeDb(conn)


# --- watchlist ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchlist_add_dedupe_and_due() -> None:
    db = await _memory_db()
    assert await add_to_watchlist(
        db, item_id=CANON_ID, claimed_price_cents=1500, now=NOW
    )
    assert await add_to_watchlist(
        db, item_id=CANON_ID, claimed_price_cents=1500, now=NOW
    )
    assert await watchlist_count(db) == 1
    due = await list_due_watchlist(db, now=NOW)
    assert [entry.item_id for entry in due] == [CANON_ID]
    await mark_watchlist_checked(db, item_id=CANON_ID, online_price_cents=24900, now=NOW)
    # Just checked: not due again inside the 6h interval.
    assert await list_due_watchlist(db, now=NOW + timedelta(hours=1)) == []
    assert await list_due_watchlist(db, now=NOW + timedelta(hours=7))


@pytest.mark.asyncio
async def test_watchlist_expiry_and_cap() -> None:
    db = await _memory_db()
    await add_to_watchlist(db, item_id="1111111", now=NOW, ttl_hours=48)
    assert await prune_expired_watchlist(db, now=NOW + timedelta(hours=49)) == 1
    for n in range(5):
        await add_to_watchlist(
            db, item_id=str(2000000 + n), now=NOW, max_items=3
        )
    assert await watchlist_count(db) == 3


# --- fanout gating --------------------------------------------------------------


class FakeChannel:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, text: str) -> None:
        self.sent.append(text)


class FakeBot:
    def __init__(self, channels: dict) -> None:
        self._channels = channels
        self.db = None

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)


async def _seed_guild(db: FakeDb, guild_id: int, *, enabled=1, retailers=("walmart",), channel_id=555):
    conn = db.require_conn()
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS guild_public_alert_settings ("
        "guild_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0, "
        "retailers_json TEXT NOT NULL DEFAULT '[]', channel_id TEXT, "
        "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
    )
    await conn.execute(
        "INSERT INTO guild_public_alert_settings VALUES (?, ?, ?, ?, ?, ?)",
        (
            guild_id,
            enabled,
            json.dumps(list(retailers)),
            f"ch:{channel_id}" if channel_id else None,
            NOW.isoformat(),
            NOW.isoformat(),
        ),
    )
    await conn.commit()


@pytest.mark.asyncio
async def test_fanout_posts_only_to_eligible_guilds() -> None:
    db = await _memory_db()
    await _seed_guild(db, 1001)  # eligible
    await _seed_guild(db, 1002, enabled=0)  # alerts off
    await _seed_guild(db, 1003, retailers=("hp",))  # no walmart
    await _seed_guild(db, 1004, channel_id=None)  # no channel
    channel = FakeChannel()
    bot = FakeBot({555: channel})
    text = render_community_report(
        title="Canon imageCLASS LBP646Cdw",
        claimed_price_cents=1500,
        claim_type="in_store",
        source="Profit Lounge",
        online_price_cents=24900,
    )
    posted = await fanout_community_report(
        bot, db, item_id=CANON_ID, text=text, claimed_price_cents=1500, now=NOW
    )
    assert posted == [1001]
    assert channel.sent == [text]
    # Dedupe: the same item + claim inside 48h does not re-post.
    posted_again = await fanout_community_report(
        bot, db, item_id=CANON_ID, text=text, claimed_price_cents=1500,
        now=NOW + timedelta(hours=1),
    )
    assert posted_again == []
    assert channel.sent == [text]


@pytest.mark.asyncio
async def test_fanout_opt_out() -> None:
    db = await _memory_db()
    await _seed_guild(db, 1001)
    assert await community_reports_allowed(db, 1001) is True
    await set_community_reports_allowed(db, 1001, False)
    assert await community_reports_allowed(db, 1001) is False
    channel = FakeChannel()
    posted = await fanout_community_report(
        FakeBot({555: channel}),
        db,
        item_id=CANON_ID,
        text="label",
        claimed_price_cents=1500,
        now=NOW,
    )
    assert posted == []
    assert channel.sent == []
