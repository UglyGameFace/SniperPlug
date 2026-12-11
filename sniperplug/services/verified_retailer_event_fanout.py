from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Callable

import discord

from sniperplug.services.autoscan_live_guild_reconciliation import list_live_public_alert_guilds
from sniperplug.services.deal_threshold_settings import get_starting_deal_percent
from sniperplug.services.dm_deal_alerts import (
    clear_dm_delivery_failures,
    dm_receipt_exists,
    list_enabled_dm_deal_alert_preferences,
    record_dm_delivery_failure,
)
from sniperplug.services.dm_deal_matching import match_dm_deal
from sniperplug.services.user_wishlist import list_wishlists_for_users
from sniperplug.services.dm_delivery_policy import (
    dm_delivery_lock,
    evaluate_dm_delivery_gate,
    record_dm_delivery_receipt,
)
from sniperplug.services.dm_delivery_telemetry import (
    record_user_dm_decision,
    record_user_dm_outcome,
)
from sniperplug.services.embed_delivery import sanitize_embed
from sniperplug.services.hd_penny_cards import build_hd_penny_card
from sniperplug.services.hd_penny_public_posts import maybe_post_hd_penny_cards
from sniperplug.services.hp_deal_cards import build_hp_deal_card
from sniperplug.services.hp_public_posts import maybe_post_hp_deal_cards
from sniperplug.services.target_deal_cards import build_target_deal_card
from sniperplug.services.target_locations import (
    target_card_matches_guild_location,
    target_card_matches_user_location,
)
from sniperplug.services.target_public_posts import maybe_post_target_deal_cards
from sniperplug.services.verified_retailer_events import (
    claim_verified_retailer_events,
    mark_verified_retailer_event_processed,
    release_verified_retailer_event,
)
from sniperplug.services.walmart_fanout_health import resolve_owner_user_id


_FANOUT_LOCK = asyncio.Lock()
log = logging.getLogger("sniperplug.retailer_event_fanout")


@dataclass(frozen=True)
class RetailerFanoutHandler:
    label: str
    build_card: Callable[..., Any]
    post_cards: Callable[..., Any]


@dataclass(frozen=True)
class VerifiedRetailerFanoutResult:
    events_claimed: int = 0
    events_processed: int = 0
    events_deferred: int = 0
    events_dead_lettered: int = 0
    guilds_checked: int = 0
    public_posts: int = 0
    public_errors: int = 0
    dm_preferences_checked: int = 0
    dm_matches: int = 0
    dm_skipped_duplicate: int = 0
    dm_skipped_daily_cap: int = 0
    dm_skipped_diversity: int = 0
    dm_sent: int = 0
    dm_disabled: int = 0
    dm_errors: int = 0
    test_dm_sent: int = 0

    def summary_line(self) -> str:
        return (
            "verified retailer fanout: "
            f"claimed **{self.events_claimed}** • processed **{self.events_processed}** • "
            f"deferred **{self.events_deferred}** • dead-lettered **{self.events_dead_lettered}** • "
            f"guild checks/posts **{self.guilds_checked}/{self.public_posts}** • "
            f"DM checked/matched/sent **{self.dm_preferences_checked}/{self.dm_matches}/{self.dm_sent}** • "
            f"DM skips duplicate/cap/diversity **{self.dm_skipped_duplicate}/{self.dm_skipped_daily_cap}/{self.dm_skipped_diversity}** • "
            f"errors public/DM **{self.public_errors}/{self.dm_errors}** • "
            f"test DM sent **{self.test_dm_sent}**"
        )


def retailer_fanout_handler(retailer: str) -> RetailerFanoutHandler | None:
    key = str(retailer or "").strip().lower()
    if key == "hp":
        return RetailerFanoutHandler(
            label="HP",
            build_card=build_hp_deal_card,
            post_cards=maybe_post_hp_deal_cards,
        )
    if key == "target":
        return RetailerFanoutHandler(
            label="Target",
            build_card=build_target_deal_card,
            post_cards=maybe_post_target_deal_cards,
        )
    if key == "home_depot":
        return RetailerFanoutHandler(
            label="Home Depot",
            build_card=build_hd_penny_card,
            post_cards=maybe_post_hd_penny_cards,
        )
    return None


async def fanout_verified_retailer_events(
    bot: Any,
    *,
    event_limit: int = 20,
) -> VerifiedRetailerFanoutResult:
    db = getattr(bot, "db", None)
    if db is None or _FANOUT_LOCK.locked():
        return VerifiedRetailerFanoutResult()

    async with _FANOUT_LOCK:
        events = await claim_verified_retailer_events(db, limit=max(1, int(event_limit)))
        if not events:
            return VerifiedRetailerFanoutResult()

        # HP/Target fanout must not inherit the Walmart scheduler's retailer gate.
        # Each canonical retailer-specific post function applies its own retailer
        # enablement check after this live-destination load.
        load_result = await list_live_public_alert_guilds(
            db,
            bot,
            required_retailer=None,
        )
        guilds = list(load_result.guilds)
        preferences = await list_enabled_dm_deal_alert_preferences(db)
        # One query for the whole batch: wishlist items ride the same DM
        # fanout as every other personal filter.
        wishlists = await list_wishlists_for_users(
            db, [preference.user_id for preference in preferences]
        )
        totals = {
            "events_processed": 0,
            "events_deferred": 0,
            "events_dead_lettered": 0,
            "guilds_checked": 0,
            "public_posts": 0,
            "public_errors": 0,
            "dm_preferences_checked": 0,
            "dm_matches": 0,
            "dm_skipped_duplicate": 0,
            "dm_skipped_daily_cap": 0,
            "dm_skipped_diversity": 0,
            "dm_sent": 0,
            "dm_disabled": 0,
            "dm_errors": 0,
            "test_dm_sent": 0,
        }

        for event in events:
            errors: list[str] = []
            retailer_key = str(event.retailer or "").strip().lower()
            handler = retailer_fanout_handler(retailer_key)
            if handler is None:
                await mark_verified_retailer_event_processed(
                    db,
                    event_key=event.event_key,
                    claim_token=event.claim_token,
                    note=(
                        "unsupported verified retailer event discarded safely: "
                        f"{event.retailer}"
                    ),
                )
                totals["events_processed"] += 1
                continue

            card = handler.build_card(event.candidate, event_key=event.event_key)
            if _is_owner_dm_test_event(event):
                # Owner-DM test events (deliveryScope=owner_dm_test) prove
                # the end-to-end path without touching any guild or member:
                # delivered to the owner only, never to public channels or
                # preference DMs.
                if await _deliver_owner_dm_test(bot, handler=handler, card=card, event=event):
                    await mark_verified_retailer_event_processed(
                        db,
                        event_key=event.event_key,
                        claim_token=event.claim_token,
                        note="owner_dm_test: delivered to the owner DM only; no guild or member delivery",
                    )
                    totals["events_processed"] += 1
                    totals["test_dm_sent"] += 1
                else:
                    release = await release_verified_retailer_event(
                        db,
                        event_key=event.event_key,
                        claim_token=event.claim_token,
                        error="owner_dm_test delivery failed",
                    )
                    if release.dead_lettered:
                        totals["events_dead_lettered"] += 1
                    else:
                        totals["events_deferred"] += 1
                continue
            for guild in guilds:
                guild_id = int(guild.guild_id)
                totals["guilds_checked"] += 1
                try:
                    if retailer_key == "target" and not await target_card_matches_guild_location(
                        db,
                        guild_id=guild_id,
                        card=card,
                    ):
                        continue
                    threshold = await get_starting_deal_percent(db, guild_id)
                    result = await handler.post_cards(
                        bot=bot,
                        guild_id=guild_id,
                        cards=[card],
                        min_public_discount=int(threshold),
                    )
                    totals["public_posts"] += int(result.posted)
                    decided = bool(
                        result.posted
                        or result.skipped_duplicate
                        or result.skipped_not_alertable
                        or result.skipped_disabled
                        or result.skipped_wrong_retailer
                    )
                    if result.errors and not decided:
                        totals["public_errors"] += len(result.errors)
                        errors.extend(result.errors)
                    elif result.errors:
                        log.info(
                            "%s fanout destination completed with notes guild=%s event=%s notes=%s",
                            handler.label,
                            guild_id,
                            event.event_key,
                            list(result.errors),
                        )
                except Exception as error:  # noqa: BLE001 - one guild cannot block others.
                    totals["public_errors"] += 1
                    errors.append(f"guild {guild_id}: {type(error).__name__}: {error}")
                    log.exception(
                        "%s public fanout failed guild=%s event=%s",
                        handler.label,
                        guild_id,
                        event.event_key,
                    )

            for preference in preferences:
                totals["dm_preferences_checked"] += 1
                if retailer_key == "target" and not await target_card_matches_user_location(
                    db,
                    user_id=preference.user_id,
                    card=card,
                ):
                    record_user_dm_decision(
                        preference.user_id,
                        event_key=event.event_key,
                        location_skipped=True,
                    )
                    continue
                decision = match_dm_deal(
                    preference,
                    card,
                    wishlist_items=wishlists.get(preference.user_id, ()),
                )
                record_user_dm_decision(
                    preference.user_id,
                    event_key=event.event_key,
                    decision=decision,
                )
                if not decision.matched:
                    continue
                totals["dm_matches"] += 1
                try:
                    async with dm_delivery_lock(preference.user_id):
                        if await dm_receipt_exists(
                            db,
                            user_id=preference.user_id,
                            deal_key=event.event_key,
                        ):
                            totals["dm_skipped_duplicate"] += 1
                            record_user_dm_outcome(preference.user_id, "duplicate")
                            continue
                        gate = await evaluate_dm_delivery_gate(
                            db,
                            preference=preference,
                            decision=decision,
                        )
                        if not gate.allowed:
                            if gate.reason == "daily_cap":
                                totals["dm_skipped_daily_cap"] += 1
                            elif gate.reason == "diversity_cap":
                                totals["dm_skipped_diversity"] += 1
                            record_user_dm_outcome(preference.user_id, gate.reason)
                            continue
                        user = bot.get_user(preference.user_id)
                        if user is None:
                            user = await bot.fetch_user(preference.user_id)
                        await user.send(
                            embed=_personal_dm_embed(
                                card,
                                decision.reason,
                                retailer_label=handler.label,
                            )
                        )
                        await record_dm_delivery_receipt(
                            db,
                            user_id=preference.user_id,
                            deal_key=event.event_key,
                            category_family=gate.category_family,
                        )
                        await clear_dm_delivery_failures(
                            db, user_id=preference.user_id
                        )
                        record_user_dm_outcome(preference.user_id, "sent")
                        totals["dm_sent"] += 1
                except discord.Forbidden as error:
                    totals["dm_disabled"] += 1
                    record_user_dm_outcome(preference.user_id, "disabled")
                    await record_dm_delivery_failure(
                        db,
                        user_id=preference.user_id,
                        error=f"Discord DMs closed: {error}",
                        disable=True,
                    )
                except discord.NotFound as error:
                    totals["dm_disabled"] += 1
                    record_user_dm_outcome(preference.user_id, "disabled")
                    await record_dm_delivery_failure(
                        db,
                        user_id=preference.user_id,
                        error=f"Discord user unavailable: {error}",
                        disable=True,
                    )
                except Exception as error:  # noqa: BLE001 - one subscriber cannot block others.
                    totals["dm_errors"] += 1
                    record_user_dm_outcome(preference.user_id, "error")
                    errors.append(
                        f"DM {preference.user_id}: {type(error).__name__}: {error}"
                    )
                    await record_dm_delivery_failure(
                        db,
                        user_id=preference.user_id,
                        error=f"{type(error).__name__}: {error}",
                        disable=False,
                    )

            if errors:
                release = await release_verified_retailer_event(
                    db,
                    event_key=event.event_key,
                    claim_token=event.claim_token,
                    error=" | ".join(errors),
                )
                if release.dead_lettered:
                    totals["events_processed"] += 1
                    totals["events_dead_lettered"] += 1
                    log.error(
                        "Verified retailer event dead-lettered event=%s attempts=%s",
                        event.event_key,
                        release.attempt_count,
                    )
                elif release.released:
                    totals["events_deferred"] += 1
                    log.warning(
                        "Verified retailer event deferred event=%s attempts=%s retry_at=%s",
                        event.event_key,
                        release.attempt_count,
                        release.retry_at,
                    )
            else:
                await mark_verified_retailer_event_processed(
                    db,
                    event_key=event.event_key,
                    claim_token=event.claim_token,
                )
                totals["events_processed"] += 1

        return VerifiedRetailerFanoutResult(events_claimed=len(events), **totals)


OWNER_DM_TEST_SCOPE = "owner_dm_test"


def _is_owner_dm_test_event(event: Any) -> bool:
    candidate = getattr(event, "candidate", None)
    attributes = getattr(candidate, "variant_attributes", None) or {}
    return str(attributes.get("deliveryScope") or "").strip() == OWNER_DM_TEST_SCOPE


async def _deliver_owner_dm_test(
    bot: Any,
    *,
    handler: RetailerFanoutHandler,
    card: Any,
    event: Any,
) -> bool:
    """Deliver one test event to the owner DM only. Never raises."""

    try:
        owner_id = await resolve_owner_user_id(bot)
        if owner_id is None:
            log.error("owner_dm_test: no owner user id configured; event=%s", event.event_key)
            return False
        user = bot.get_user(owner_id)
        if user is None:
            user = await bot.fetch_user(owner_id)
        if user is None:
            log.error("owner_dm_test: owner user %s not resolvable", owner_id)
            return False
        embed = _personal_dm_embed(
            card,
            "End-to-end delivery test — this is NOT a real deal.",
            retailer_label=handler.label,
        )
        await user.send(
            content=(
                "🧪 **TEST — SniperPlug end-to-end alert test.** This is not a real "
                "deal and nothing is actually discounted. It proves the verified-event "
                "→ fanout → owner-DM path works. This test event was delivered to you "
                "only: no channel post, no member DMs."
            ),
            embed=embed,
        )
        log.info("owner_dm_test delivered event=%s", event.event_key)
        return True
    except Exception:  # noqa: BLE001 - a failed test DM must defer, not crash fanout.
        log.exception("owner_dm_test delivery failed event=%s", getattr(event, "event_key", "?"))
        return False


def _personal_dm_embed(
    card: Any,
    reason: str,
    *,
    retailer_label: str,
) -> discord.Embed:
    source = getattr(card, "embed", None)
    embed = (
        discord.Embed.from_dict(source.to_dict())
        if source is not None
        else discord.Embed(title=f"{retailer_label} deal")
    )
    value = (
        f"{reason}\n"
        f"This came from your opt-in `/walmart my-alerts` filter and was verified against the exact {retailer_label} structured offer. "
        "Prices can change; recheck the product before buying."
    )
    if len(embed.fields) < 25:
        embed.add_field(
            name="🔔 Your smart alert",
            value=value[:1024],
            inline=False,
        )
    return sanitize_embed(embed)
