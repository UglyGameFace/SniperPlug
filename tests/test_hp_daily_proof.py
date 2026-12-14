from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import aiosqlite

from sniperplug.hp_watcher.storage import (
    PRODUCT_TABLE,
    ensure_hp_watcher_tables,
    set_health_value,
)
from sniperplug.services.hp_daily_proof import (
    STATE_TABLE,
    compute_hp_daily_proof,
    maybe_send_hp_daily_proof,
)
from sniperplug.services.verified_retailer_events import (
    ensure_verified_retailer_event_table,
    publish_verified_retailer_event,
)
from sniperplug.models.candidate import SourceCandidate


NOW = datetime(2026, 12, 11, 13, 30, tzinfo=timezone.utc)


class FakeUser:
    def __init__(self):
        self.sent: list[str] = []

    async def send(self, text):
        self.sent.append(text)


class FakeBot:
    def __init__(self, user):
        self._user = user

    def get_user(self, owner_id):
        return self._user


class FakeDatabase:
    def __init__(self, conn):
        self.conn = conn

    def require_conn(self):
        return self.conn


async def _seed(db, conn, *, checked_offsets=(10, 30, 50)):
    await ensure_hp_watcher_tables(db)
    await ensure_verified_retailer_event_table(db)
    await set_health_value(db, "service_status", "healthy")
    stamp = NOW.isoformat()
    # Three Tier-1 computers (catalog value >= $1,000), all priced, with
    # offer checks 10/30/50 seconds before NOW -> median age 30s.
    for index, offset in enumerate(checked_offsets):
        checked = (NOW - timedelta(seconds=offset)).isoformat()
        await conn.execute(
            f"""
            INSERT INTO {PRODUCT_TABLE} (
                product_key, product_url, sku, catalog_entry_id, title,
                image_url, first_seen_at, last_seen_at, page_next_check_at,
                offer_next_check_at, offer_checked_at,
                current_price_cents, reference_price_cents
            ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"hp-product:t1-{index}",
                f"https://www.hp.com/us-en/shop/pdp/hp-omnibook-laptop-{index}",
                f"T1SKU{index}",
                f"900{index}",
                "HP OmniBook Laptop",
                stamp, stamp, stamp, stamp, checked,
                150_000, 200_000,
            ),
        )
        await conn.execute(
            """
            INSERT INTO hp_store_offer_state (
                offer_key, product_key, sku, catalog_entry_id,
                current_price_cents, reference_price_cents,
                lowest_price_cents, first_seen_at, last_seen_at,
                last_price_change_at
            ) VALUES (?, ?, ?, ?, 150000, 200000, 150000, ?, ?, ?)
            """,
            (f"offer:t1-{index}", f"hp-product:t1-{index}", f"T1SKU{index}",
             f"900{index}", stamp, stamp, stamp),
        )
    # One unpriced computer SKU (no offer state anywhere).
    await conn.execute(
        f"""
        INSERT INTO {PRODUCT_TABLE} (
            product_key, product_url, sku, catalog_entry_id, title,
            image_url, first_seen_at, last_seen_at, page_next_check_at,
            offer_next_check_at
        ) VALUES ('hp-product:blind', 'https://www.hp.com/us-en/shop/pdp/hp-zbook-laptop',
                  'BLIND1', '9010', 'HP ZBook Laptop', '', ?, ?, ?, ?)
        """,
        (stamp, stamp, stamp, stamp),
    )
    # One service plan: never part of any count that matters here, and
    # its SKU must not leak into the Tier-1 pool even at $2,000.
    await conn.execute(
        f"""
        INSERT INTO {PRODUCT_TABLE} (
            product_key, product_url, sku, catalog_entry_id, title,
            image_url, first_seen_at, last_seen_at, page_next_check_at,
            offer_next_check_at, current_price_cents, reference_price_cents
        ) VALUES ('hp-product:plan', 'https://www.hp.com/us-en/shop/pdp/hp-3y-onsite-notebook',
                  'PLAN1', '9011', 'HP 3y Onsite Notebook', '', ?, ?, ?, ?, 200000, 200000)
        """,
        (stamp, stamp, stamp, stamp),
    )
    await conn.commit()


def _candidate() -> SourceCandidate:
    return SourceCandidate(
        source_key="hp_store_watcher",
        retailer="HP",
        title="HP OmniBook Laptop",
        product_url="https://www.hp.com/us-en/shop/pdp/hp-omnibook-laptop-0",
        current_price=1500.0,
        typical_price=2000.0,
        sku="T1SKU0",
    )


def test_daily_proof_line_composition_from_seeded_data(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed(db, conn)
        await publish_verified_retailer_event(
            db,
            event_key="hp-event:test-1",
            retailer="hp",
            product_key="hp-product:t1-0",
            event_type="price_drop",
            candidate=_candidate(),
            source_verified_at=NOW.isoformat(),
        )

        proof = await compute_hp_daily_proof(db, now=NOW)
        assert proof is not None
        assert proof.service_status == "healthy"
        assert proof.tier1_pool == 3
        assert proof.tier1_median_recheck_seconds == 30.0
        assert proof.tier1_fresh_90s == 3  # all checked 10/30/50s ago
        assert proof.api_unpriced_skus == 2  # BLIND1 + PLAN1 have no offer state
        assert proof.hp_events_24h == 1
        line = proof.line()
        assert line == (
            "HP daily: watcher healthy • Tier-1 pool 3, median recheck 30s • "
            "Tier-1 fresh 3/3 (90s) • "
            "API-unpriced SKUs 2 (page watch covers 0) • HP events 24h: 1"
        )
        await conn.close()

    asyncio.run(run())


def test_daily_proof_fresh_count_separates_burst_snapshot_from_slowdown() -> None:
    # A snapshot minutes after an HP failure burst: most Tier-1 checks
    # are minutes old, so the median reads like a slowdown — the fresh
    # count shows only the still-fresh slice instead of hiding it.
    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed(db, conn, checked_offsets=(10, 300, 5000))

        proof = await compute_hp_daily_proof(db, now=NOW)
        assert proof is not None
        assert proof.tier1_pool == 3
        assert proof.tier1_median_recheck_seconds == 300.0
        assert proof.tier1_fresh_90s == 1
        line = proof.line()
        assert "median recheck 5.0m" in line
        assert "Tier-1 fresh 1/3 (90s)" in line
        await conn.close()

    asyncio.run(run())


def test_daily_proof_sends_once_per_day(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await _seed(db, conn)
        user = FakeUser()
        bot = FakeBot(user)

        # Before the send hour: nothing.
        sent = await maybe_send_hp_daily_proof(
            bot, db, now=NOW.replace(hour=12, minute=59)
        )
        assert sent is False and user.sent == []

        # At/after 13:00 UTC: exactly one DM with the composed line.
        sent = await maybe_send_hp_daily_proof(bot, db, now=NOW)
        assert sent is True
        assert len(user.sent) == 1
        assert "HP daily: watcher healthy" in user.sent[0]
        assert "Tier-1 pool 3, median recheck 30s" in user.sent[0]

        # Same day, later: deduped by the state row.
        sent = await maybe_send_hp_daily_proof(
            bot, db, now=NOW + timedelta(hours=3)
        )
        assert sent is False and len(user.sent) == 1

        cursor = await conn.execute(
            f"SELECT last_sent_date, last_line FROM {STATE_TABLE} WHERE scope = 'global'"
        )
        row = await cursor.fetchone()
        assert row[0] == NOW.date().isoformat()
        assert "HP daily:" in row[1]

        # Next day at the send hour: sends again.
        sent = await maybe_send_hp_daily_proof(
            bot, db, now=NOW + timedelta(days=1)
        )
        assert sent is True and len(user.sent) == 2
        await conn.close()

    asyncio.run(run())


def test_daily_proof_silent_when_watcher_never_ran(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        user = FakeUser()
        proof = await compute_hp_daily_proof(db, now=NOW)
        assert proof is None
        sent = await maybe_send_hp_daily_proof(FakeBot(user), db, now=NOW)
        assert sent is False and user.sent == []
        await conn.close()

    asyncio.run(run())
