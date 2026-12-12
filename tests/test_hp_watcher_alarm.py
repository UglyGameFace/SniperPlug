from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import aiosqlite

from sniperplug.hp_watcher.storage import (
    PRODUCT_TABLE,
    ensure_hp_watcher_tables,
    set_health_value,
)
from sniperplug.services.hp_watcher_alarm import (
    STATE_TABLE,
    build_hp_alarm_message,
    evaluate_hp_alarm_snapshot,
    maybe_send_hp_watcher_alarm,
    parse_cycle_requested,
)

NOW = datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc)


def _evaluate(**overrides):
    kwargs = dict(
        service_status="healthy",
        last_cycle_summary="HP watcher cycle: offers=76/80 offer_failures=0 events=0",
        identified_products=4182,
        max_offer_checked_at=(NOW - timedelta(minutes=1)).isoformat(),
        last_successful_cycle_at=(NOW - timedelta(minutes=1)).isoformat(),
        zero_claim_since="",
        alarm_fired=False,
        alarm_fired_at="",
        alarm_attempt_at="",
        now=NOW,
    )
    kwargs.update(overrides)
    return evaluate_hp_alarm_snapshot(**kwargs)


def test_parse_cycle_requested() -> None:
    assert parse_cycle_requested("HP watcher cycle: offers=0/0 events=0") == 0
    assert parse_cycle_requested("HP watcher cycle: offers=76/80 events=0") == 80
    assert parse_cycle_requested("no counts here") is None
    assert parse_cycle_requested("") is None


def test_healthy_watcher_does_not_fire() -> None:
    evaluation = _evaluate()
    assert not evaluation.active
    assert not evaluation.should_fire
    assert not evaluation.should_recover


def test_zero_claims_sustained_over_ten_minutes_fires() -> None:
    evaluation = _evaluate(
        last_cycle_summary="HP watcher cycle: offers=0/0 events=0",
        zero_claim_since=(NOW - timedelta(minutes=15)).isoformat(),
    )
    assert evaluation.active
    assert evaluation.should_fire
    assert any("0 offers" in condition for condition in evaluation.conditions)


def test_zero_claims_under_ten_minutes_does_not_fire() -> None:
    evaluation = _evaluate(
        last_cycle_summary="HP watcher cycle: offers=0/0 events=0",
        zero_claim_since=(NOW - timedelta(minutes=5)).isoformat(),
    )
    assert not evaluation.should_fire


def test_stale_offer_checks_fire() -> None:
    evaluation = _evaluate(
        max_offer_checked_at=(NOW - timedelta(minutes=30)).isoformat(),
    )
    assert evaluation.should_fire
    assert any("price-checked" in condition for condition in evaluation.conditions)


def test_degraded_with_recent_successful_cycle_does_not_fire() -> None:
    """The 2026-12-12 incident, mirrored: one cycle died on a
    transient database lock and flipped the status to degraded while
    pricing was landing fine (check 0-1 minutes old, previous cycle
    successful a minute earlier). That must not fire."""

    evaluation = _evaluate(
        service_status="degraded",
        max_offer_checked_at=NOW.isoformat(),
        last_successful_cycle_at=(NOW - timedelta(minutes=1)).isoformat(),
        last_cycle_summary=(
            "HP watcher cycle: sitemaps=1 failures=1 offers=280/280 "
            "offer_failures=0 events=0"
        ),
    )
    assert not evaluation.active
    assert not evaluation.should_fire


def test_degraded_sustained_without_successful_cycle_fires() -> None:
    evaluation = _evaluate(
        service_status="degraded",
        last_successful_cycle_at=(NOW - timedelta(minutes=30)).isoformat(),
    )
    assert evaluation.should_fire
    assert any("degraded" in condition for condition in evaluation.conditions)


def test_degraded_with_no_successful_cycle_on_record_fires() -> None:
    evaluation = _evaluate(
        service_status="degraded",
        last_successful_cycle_at="",
    )
    assert evaluation.should_fire
    assert any("degraded" in condition for condition in evaluation.conditions)


def test_alarm_message_does_not_claim_pricing_stopped_when_checks_fresh() -> None:
    """An episode that fires via the zero-claim leg while price
    checks are fresh must not tell the owner pricing stopped."""

    evaluation = _evaluate(
        last_cycle_summary="HP watcher cycle: offers=0/0 events=0",
        zero_claim_since=(NOW - timedelta(minutes=15)).isoformat(),
    )
    assert evaluation.should_fire
    message = build_hp_alarm_message(evaluation)
    assert "will not post until the watcher is pricing again" not in message
    assert "Price checks are still landing" in message


def test_alarm_message_claims_pricing_stopped_only_when_stale() -> None:
    evaluation = _evaluate(
        max_offer_checked_at=(NOW - timedelta(minutes=30)).isoformat(),
    )
    assert evaluation.should_fire
    message = build_hp_alarm_message(evaluation)
    assert "will not post until the watcher is pricing again" in message


def test_no_identified_products_suppresses_claim_triggers() -> None:
    evaluation = _evaluate(
        identified_products=0,
        max_offer_checked_at="",
        last_cycle_summary="HP watcher cycle: offers=0/0 events=0",
        zero_claim_since=(NOW - timedelta(hours=2)).isoformat(),
    )
    assert not evaluation.active
    assert not evaluation.should_fire


def test_fired_episode_reminds_only_after_six_hours() -> None:
    stale = dict(
        max_offer_checked_at=(NOW - timedelta(minutes=30)).isoformat(),
        alarm_fired=True,
    )
    early = _evaluate(alarm_fired_at=(NOW - timedelta(hours=2)).isoformat(), **stale)
    assert not early.should_fire
    assert not early.should_remind
    late = _evaluate(alarm_fired_at=(NOW - timedelta(hours=7)).isoformat(), **stale)
    assert late.should_remind


def test_recent_attempt_blocks_refire() -> None:
    evaluation = _evaluate(
        max_offer_checked_at=(NOW - timedelta(minutes=30)).isoformat(),
        alarm_attempt_at=(NOW - timedelta(minutes=10)).isoformat(),
    )
    assert evaluation.active
    assert not evaluation.should_fire


def test_cleared_signature_after_firing_recovers() -> None:
    evaluation = _evaluate(alarm_fired=True)
    assert not evaluation.active
    assert evaluation.should_recover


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


def test_alarm_end_to_end_against_simulated_stale_health(monkeypatch) -> None:
    """Full path against a test database seeded with the starvation
    signature — the production watcher is never touched."""

    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        await ensure_hp_watcher_tables(db)
        old = (NOW - timedelta(hours=3)).isoformat()
        await conn.execute(
            f"""
            INSERT INTO {PRODUCT_TABLE} (
                product_key, product_url, sku, catalog_entry_id, title,
                image_url, first_seen_at, last_seen_at, page_next_check_at,
                offer_next_check_at, offer_checked_at
            ) VALUES ('hp-product:x', 'https://www.hp.com/us-en/shop/pdp/x',
                      'SKU1', '111', 'HP OmniBook Laptop', '', ?, ?, ?, ?, ?)
            """,
            (old, old, old, old, old),
        )
        await conn.commit()
        await set_health_value(db, "service_status", "healthy")
        await set_health_value(
            db, "last_cycle_summary", "HP watcher cycle: offers=0/0 events=0"
        )

        user = FakeUser()
        bot = FakeBot(user)

        # First evaluation starts the zero-claim clock; the stale-check
        # trigger (3h old) fires immediately.
        sent = await maybe_send_hp_watcher_alarm(bot, db, now=NOW)
        assert sent is True
        assert len(user.sent) == 1
        assert "stuck" in user.sent[0]

        # Already fired: no repeat DM on the next evaluation.
        sent = await maybe_send_hp_watcher_alarm(
            bot, db, now=NOW + timedelta(minutes=20)
        )
        assert sent is False
        assert len(user.sent) == 1

        # Watcher recovers: fresh checks and a claiming cycle.
        fresh = (NOW + timedelta(minutes=25)).isoformat()
        await conn.execute(
            f"UPDATE {PRODUCT_TABLE} SET offer_checked_at = ?", (fresh,)
        )
        await conn.commit()
        await set_health_value(
            db, "last_cycle_summary", "HP watcher cycle: offers=40/80 events=0"
        )
        sent = await maybe_send_hp_watcher_alarm(
            bot, db, now=NOW + timedelta(minutes=25)
        )
        assert sent is True
        assert len(user.sent) == 2
        assert "recovered" in user.sent[1]

        cursor = await conn.execute(
            f"SELECT alarm_fired FROM {STATE_TABLE} WHERE scope = 'global'"
        )
        row = await cursor.fetchone()
        assert int(row[0]) == 0
        await conn.close()

    asyncio.run(run())


def test_alarm_silent_when_watcher_never_ran(monkeypatch) -> None:
    monkeypatch.setenv("SNIPERPLUG_OWNER_USER_ID", "424242")

    async def run() -> None:
        conn = await aiosqlite.connect(":memory:")
        conn.row_factory = aiosqlite.Row
        db = FakeDatabase(conn)
        user = FakeUser()
        sent = await maybe_send_hp_watcher_alarm(FakeBot(user), db, now=NOW)
        assert sent is False
        assert user.sent == []
        await conn.close()

    asyncio.run(run())
