from __future__ import annotations

import asyncio
from types import SimpleNamespace

import aiosqlite

from sniperplug.models.candidate import SourceCandidate
from sniperplug.services import verified_retailer_event_fanout as fanout_module
from sniperplug.services.verified_retailer_events import (
    EVENT_TABLE,
    ensure_verified_retailer_event_table,
    publish_verified_retailer_event,
)


class FakeUser:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, content=None, embed=None):
        self.sent.append({"content": content, "embed": embed})


class FakeBot:
    def __init__(self, db, user):
        self.db = db
        self._user = user

    def get_user(self, owner_id):
        return self._user

    async def fetch_user(self, owner_id):
        return self._user


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


def _candidate(*, scoped: bool) -> SourceCandidate:
    attributes = {"api_current_price": 100.0, "api_reference_price": 2000.0,
                  "api_discount_percent": 95.0}
    if scoped:
        attributes["deliveryScope"] = "owner_dm_test"
    return SourceCandidate(
        source_key="hp_store_watcher",
        retailer="HP",
        title="[TEST] HP OmniBook Laptop" if scoped else "HP OmniBook Laptop",
        product_url="https://www.hp.com/us-en/shop/pdp/hp-omnibook-laptop",
        current_price=100.0,
        typical_price=2000.0,
        sku="T1SKU0",
        variant_attributes=attributes,
    )


def _install_fanout_fakes(monkeypatch, post_calls: list) -> None:
    async def fake_guilds(db, bot, required_retailer=None):
        return SimpleNamespace(guilds=(SimpleNamespace(guild_id=111),))

    async def fake_preferences(db):
        return []

    async def fake_wishlists(db, user_ids):
        return {}

    async def fake_threshold(db, guild_id):
        return 0

    async def fake_post_cards(**kwargs):
        post_calls.append(kwargs)
        return SimpleNamespace(
            posted=1, skipped_duplicate=0, skipped_not_alertable=0,
            skipped_disabled=0, skipped_wrong_retailer=0, errors=[],
        )

    monkeypatch.setattr(fanout_module, "list_live_public_alert_guilds", fake_guilds)
    monkeypatch.setattr(fanout_module, "list_enabled_dm_deal_alert_preferences", fake_preferences)
    monkeypatch.setattr(fanout_module, "list_wishlists_for_users", fake_wishlists)
    monkeypatch.setattr(fanout_module, "get_starting_deal_percent", fake_threshold)
    monkeypatch.setattr(fanout_module, "maybe_post_hp_deal_cards", fake_post_cards)


def test_owner_dm_test_event_goes_to_owner_only(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")
    post_calls: list = []
    _install_fanout_fakes(monkeypatch, post_calls)

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_verified_retailer_event_table(db)
        await publish_verified_retailer_event(
            db,
            event_key="hp-event:owner-dm-test-1",
            retailer="hp",
            product_key="hp-product:t1-0",
            event_type="price_drop",
            candidate=_candidate(scoped=True),
            source_verified_at="2026-12-11T06:00:00+00:00",
        )
        user = FakeUser()
        result = await fanout_module.fanout_verified_retailer_events(FakeBot(db, user))

        assert result.events_claimed == 1
        assert result.events_processed == 1
        assert result.test_dm_sent == 1
        # The public posting path was never invoked, and no guild was checked.
        assert post_calls == []
        assert result.guilds_checked == 0
        assert result.public_posts == 0
        assert result.dm_preferences_checked == 0
        # Exactly one DM, to the owner, clearly labeled as a test.
        assert len(user.sent) == 1
        assert "TEST" in (user.sent[0]["content"] or "")
        assert "not a real" in (user.sent[0]["content"] or "")
        # Event is terminally processed so it cannot re-fire.
        cursor = await conn.execute(
            f"SELECT processed_at, last_error FROM {EVENT_TABLE} WHERE event_key = ?",
            ("hp-event:owner-dm-test-1",),
        )
        row = await cursor.fetchone()
        assert row[0]
        assert "owner_dm_test" in row[1]
        await conn.close()

    asyncio.run(run())


def test_unscoped_event_still_uses_public_path(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")
    post_calls: list = []
    _install_fanout_fakes(monkeypatch, post_calls)

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_verified_retailer_event_table(db)
        await publish_verified_retailer_event(
            db,
            event_key="hp-event:normal-1",
            retailer="hp",
            product_key="hp-product:t1-0",
            event_type="price_drop",
            candidate=_candidate(scoped=False),
            source_verified_at="2026-12-11T06:00:00+00:00",
        )
        user = FakeUser()
        result = await fanout_module.fanout_verified_retailer_events(FakeBot(db, user))

        assert result.test_dm_sent == 0
        assert len(post_calls) == 1  # normal guild posting happened
        assert result.public_posts == 1
        assert user.sent == []  # owner got no DM for a normal event
        await conn.close()

    asyncio.run(run())
