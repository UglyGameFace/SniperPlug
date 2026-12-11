from __future__ import annotations

import asyncio
import os
import platform
import sys
import time

from discord.ext import tasks

from sniperplug.cogs import auto_scan_runner as legacy
from sniperplug.cogs import resilient_auto_scan_runner as resilient
from sniperplug.providers.registry import provider_registry
from sniperplug.providers.walmart_lookup_batch_cache import BATCH_LOOKUP_MAX_IDS
from sniperplug.services.walmart_exact_queue_runtime import ExactQueueRuntimeResult
from sniperplug.services.walmart_posted_deal_expiry import sweep_posted_walmart_deals
from sniperplug.services.autoscan_live_guild_reconciliation import (
    list_live_public_alert_guilds,
    reconcile_live_public_alert_setups,
)
from sniperplug.services.hp_daily_proof import maybe_send_hp_daily_proof
from sniperplug.services.hp_watcher_alarm import maybe_send_hp_watcher_alarm
from sniperplug.services.storage_wal_guard import maybe_maintain_wal
from sniperplug.services.verified_retailer_event_fanout import (
    fanout_verified_retailer_events,
)
from sniperplug.services.walmart_catalog_discovery_only import (
    discover_walmart_catalog_candidates,
)
from sniperplug.services.walmart_fresh_work_policy import (
    catalog_backpressure_reason,
)
from sniperplug.services.walmart_global_catalog_autoscan import (
    CLAIM_LEASE_SECONDS as GLOBAL_CATALOG_CLAIM_LEASE_SECONDS,
    claim_next_catalog_routes,
    complete_catalog_claim,
    load_global_catalog_state,
    release_catalog_claim,
)
from sniperplug.services.walmart_global_deal_fanout_bulk import (
    fanout_recent_exact_walmart_deals,
    maybe_prune_global_deal_event_storage_bounded,
)
from sniperplug.services.walmart_exact_queue_maintenance import (
    maybe_prune_walmart_exact_queue_bounded,
)
from sniperplug.services.walmart_exact_queue_pressure import (
    bounded_pressure_summary,
    load_walmart_exact_queue_pressure,
)
from sniperplug.services.walmart_exact_runtime_schema import (
    ensure_exact_runtime_schema_once,
)
from sniperplug.services.walmart_exact_queue_bulk_runtime import (
    process_actionable_walmart_exact_queue_batch,
)
from sniperplug.services.walmart_extreme_price_fanout import fanout_recent_extreme_walmart_prices
from sniperplug.services.walmart_request_coordinator import (
    walmart_quota_snapshot,
    walmart_request_coordinator,
)
from sniperplug.services.walmart_worker_cycle_health import (
    record_worker_cycle_outcome,
)


GLOBAL_RECONCILIATION_MINUTES = 30
GLOBAL_DISCOVERY_INITIAL_DELAY_SECONDS = 45
GLOBAL_DISCOVERY_INTERVAL_SECONDS = 60
GLOBAL_DISCOVERY_BUSY_RETRY_SECONDS = 15
GLOBAL_DISCOVERY_MIN_DISCOUNT = 10
# Sniper-first (Phase A2): 2 broad routes + 2 price-sorted sniper searches
# per 60s batch, inside the unchanged 4-searches/minute budget. Broad
# rotation is ~140 min for the 279-route pool; sniper revisit is ~16 min.
# The route count is pinned by
# tests/test_walmart_catalog_coverage.py::test_catalog_route_pool_includes_every_open_box_preset_query.
GLOBAL_DISCOVERY_ROUTES_PER_BATCH = 2
GLOBAL_BACKPRESSURE_LOG_INTERVAL_SECONDS = 5 * 60
GLOBAL_CLAIM_BUSY_LOG_INTERVAL_SECONDS = 60
GLOBAL_FANOUT_EVENT_LIMIT = 20
# One batched Product Lookup carries up to 20 item IDs (#308), so a 20-row
# claim costs the same single API request an 8-row claim did. This raises the
# steady verification ceiling from 24 to 60 items/minute without new requests;
# per-item fallbacks still run only for items the batch response omitted.
GLOBAL_EXACT_QUEUE_BATCH_SIZE = BATCH_LOOKUP_MAX_IDS
GLOBAL_EXACT_QUEUE_CONCURRENCY = 2
GLOBAL_EXACT_QUEUE_INTERVAL_SECONDS = 20
MIN_WORKER_YIELD_SECONDS = 1.0


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(1.0, float(raw))
    except ValueError:
        return default


# Cycle deadlines (Phase A3). A timeout aborts one cycle, never the worker
# task: the worker loop catches the raised TimeoutError, logs, and runs the
# next scheduled cycle. Queued rows stay queued (claims keep their lease
# until it expires, then become claimable again); nothing is marked
# failed/expired by a timeout alone.
#
# Exact 600s: worst-case legitimate drain batch is 24 items / 4 lanes at the
# 50s per-item hard timeout = 300s of fetch, plus prefetch/persistence/
# fanout, so 600s cannot false-fire on a slow-but-live batch. Catalog 300s:
# a batch is 4 provider searches, each bounded by its own provider timeout.
EXACT_WORKER_CYCLE_TIMEOUT_SECONDS = _env_float(
    "WALMART_EXACT_WORKER_CYCLE_TIMEOUT_SECONDS", 600.0
)
CATALOG_DISCOVERY_TIMEOUT_SECONDS = _env_float(
    "WALMART_CATALOG_DISCOVERY_TIMEOUT_SECONDS", 300.0
)


class AutoScanRunnerCog(resilient.AutoScanRunnerCog):
    """Global discovery plus exact-priority per-destination deal fanout.

    Catalog work discovers and queues item IDs. The exact worker owns item,
    selected offer, seller, variant, fulfillment, current-price, and trusted
    reference-price verification. Individual Walmart HTTP calls are coordinated
    by priority; no catalog/manual job may own the provider for its whole run.
    """

    def __init__(self, bot):
        super().__init__(bot)
        self._walmart_catalog_discovery_task: asyncio.Task | None = None
        self._last_backpressure_log_monotonic = 0.0
        self._last_claim_busy_log_monotonic = 0.0
        self._catalog_active = False
        self._exact_active = False
        self._reconciliation_active = False
        # Instance attributes (not module constants) so tests can shrink
        # the deadlines without touching process env.
        self._exact_cycle_timeout_seconds = EXACT_WORKER_CYCLE_TIMEOUT_SECONDS
        self._catalog_discovery_timeout_seconds = CATALOG_DISCOVERY_TIMEOUT_SECONDS

    async def cog_load(self) -> None:
        # The inherited per-guild scheduled route loop is intentionally not
        # started. Its manual command methods and exact safety gates remain.
        self.global_reconciliation_loop.start()
        self._event_loop_watchdog_task = asyncio.create_task(
            self._event_loop_watchdog(),
            name="sniperplug-event-loop-watchdog",
        )
        self._walmart_verification_queue_task = asyncio.create_task(
            self._walmart_exact_verification_worker(),
            name="sniperplug-walmart-exact-verification-queue",
        )
        self._walmart_catalog_discovery_task = asyncio.create_task(
            self._walmart_global_catalog_worker(),
            name="sniperplug-walmart-global-catalog-autoscan",
        )
        self._runtime_phase = "idle"
        legacy.log.info(
            "Autoscan global architecture active python=%s platform=%s "
            "per_guild_discovery=false global_catalog_routes_per_batch=%s "
            "global_catalog_interval_s=%s catalog_claim_lease_s=%s exact_queue_batch=%s "
            "exact_queue_interval_s=%s global_exact_fanout=true personal_dm_alerts=true "
            "external_verified_event_fanout=true terminal_identity_quarantine=true "
            "exact_parse_off_event_loop=true bulk_exact_persistence=true "
            "fresh_work_priority=true bulk_fanout=true "
            "catalog_discovery_only=true bounded_claim_steps=true "
            "scheduled_rechecks_never_drain=true "
            "request_level_provider_priority=true fixed_rate_exact_worker=true "
            "catalog_cannot_own_exact_worker=true bounded_queue_pressure=true "
            "maintenance_after_all_fanout=true background_full_queue_scans=false",
            platform.python_version(),
            sys.platform,
            GLOBAL_DISCOVERY_ROUTES_PER_BATCH,
            GLOBAL_DISCOVERY_INTERVAL_SECONDS,
            GLOBAL_CATALOG_CLAIM_LEASE_SECONDS,
            GLOBAL_EXACT_QUEUE_BATCH_SIZE,
            GLOBAL_EXACT_QUEUE_INTERVAL_SECONDS,
        )

    async def cog_unload(self) -> None:
        self.global_reconciliation_loop.cancel()
        tasks_to_cancel = tuple(
            task
            for task in (
                self._event_loop_watchdog_task,
                self._walmart_verification_queue_task,
                self._walmart_catalog_discovery_task,
            )
            if task is not None
        )
        self._event_loop_watchdog_task = None
        self._walmart_verification_queue_task = None
        self._walmart_catalog_discovery_task = None
        self._runtime_phase = "unloading"
        for task in tasks_to_cancel:
            task.cancel()
        if tasks_to_cancel:
            await asyncio.gather(*tasks_to_cancel, return_exceptions=True)

    @tasks.loop(minutes=GLOBAL_RECONCILIATION_MINUTES)
    async def global_reconciliation_loop(self) -> None:
        await self.bot.wait_until_ready()
        self._reconciliation_active = True

        try:
            self._runtime_phase = "setup_reconciliation"
            repair_summary = await reconcile_live_public_alert_setups(
                self.bot.db,
                self.bot,
            )
            legacy.log.info(
                "Autoscan live-guild setup reconciliation complete "
                "ghost_rows_deleted=%s ghost_rows_quarantined=%s "
                "stale_replica_rows_ignored=%s repaired=%s healthy=%s needs_action=%s",
                repair_summary.get("ghost_rows_deleted", 0),
                repair_summary.get("ghost_rows_quarantined", 0),
                repair_summary.get("ghost_rows_already_quarantined", 0),
                repair_summary.get("repaired", 0),
                repair_summary.get("healthy", 0),
                repair_summary.get("needs_action", 0),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            legacy.log.exception(
                "Autoscan live-guild setup reconciliation failed safely"
            )
        finally:
            self._runtime_phase = "idle"

        try:
            load_result = await list_live_public_alert_guilds(
                self.bot.db,
                self.bot,
            )
            guilds = list(load_result.guilds)
            legacy.log.info(
                "Autoscan eligible fanout guilds count=%s guild_ids=%s",
                len(guilds),
                [int(guild.guild_id) for guild in guilds],
            )
            if load_result.stale_visible_ids:
                legacy.log.debug(
                    "Ignored non-live public-alert rows during fanout enrollment "
                    "guild_ids=%s tombstoned=%s",
                    list(load_result.stale_visible_ids),
                    list(load_result.tombstoned_visible_ids),
                )

            fanout = await fanout_recent_exact_walmart_deals(
                self.bot,
                event_limit=GLOBAL_FANOUT_EVENT_LIMIT,
            )
            if (
                fanout.new_events
                or fanout.events_processed
                or fanout.public_posts
                or fanout.dm_sent
            ):
                legacy.log.info(fanout.summary_line())
            await self._fanout_external_verified_events()
        except asyncio.CancelledError:
            raise
        except Exception:
            legacy.log.exception(
                "Global exact-deal reconciliation/fanout failed safely"
            )
        finally:
            self._reconciliation_active = False

    @global_reconciliation_loop.before_loop
    async def before_global_reconciliation_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _walmart_global_catalog_worker(self) -> None:
        await self.bot.wait_until_ready()
        await asyncio.sleep(GLOBAL_DISCOVERY_INITIAL_DELAY_SECONDS)
        try:
            while True:
                cycle_started = time.monotonic()
                if self._any_foreground_walmart_scan_busy():
                    await asyncio.sleep(GLOBAL_DISCOVERY_BUSY_RETRY_SECONDS)
                    continue

                health_error = await legacy.provider_health_error_message()
                if health_error:
                    legacy.log.info(
                        "Global Walmart catalog discovery paused: %s",
                        health_error,
                    )
                    await asyncio.sleep(5 * 60)
                    continue

                # The exact worker and catalog worker start independently. Pressure
                # uses INDEXED BY on runtime indexes that may not exist yet when
                # catalog starts first (or when the DB connection is replaced).
                # Reuse the per-connection, locked schema initializer before read.
                try:
                    await ensure_exact_runtime_schema_once(self.bot.db)
                    queue_pressure = await load_walmart_exact_queue_pressure(self.bot.db)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A transient schema/database failure must pause discovery,
                    # not permanently kill the task or advance its durable cursor.
                    legacy.log.exception(
                        "Global Walmart catalog pressure readiness failed; "
                        "retrying next cycle without advancing the catalog claim"
                    )
                    await _sleep_fixed_rate(
                        cycle_started, GLOBAL_DISCOVERY_INTERVAL_SECONDS
                    )
                    continue
                backpressure = catalog_backpressure_reason(queue_pressure)
                if backpressure:
                    now = time.monotonic()
                    if (
                        now - self._last_backpressure_log_monotonic
                        >= GLOBAL_BACKPRESSURE_LOG_INTERVAL_SECONDS
                    ):
                        legacy.log.info(
                            "Global Walmart catalog discovery paused by %s",
                            backpressure,
                        )
                        self._last_backpressure_log_monotonic = now
                    await asyncio.sleep(GLOBAL_DISCOVERY_INTERVAL_SECONDS)
                    continue

                # Quota pause (Phase A3): defer the whole batch, drop
                # nothing, crash nothing. The durable claim is never taken
                # while paused, so the cursor simply does not advance.
                try:
                    quota = walmart_quota_snapshot()
                except Exception:
                    quota = None
                if quota is not None and not quota.allowed:
                    legacy.log.info(
                        "Global Walmart catalog discovery paused by quota: %s",
                        quota.reason,
                    )
                    await asyncio.sleep(GLOBAL_DISCOVERY_INTERVAL_SECONDS)
                    continue

                claim = None
                claim_completed = False
                try:
                    claim = await claim_next_catalog_routes(
                        self.bot.db,
                        route_count=GLOBAL_DISCOVERY_ROUTES_PER_BATCH,
                    )
                    if claim is None:
                        now = time.monotonic()
                        if (
                            now - self._last_claim_busy_log_monotonic
                            >= GLOBAL_CLAIM_BUSY_LOG_INTERVAL_SECONDS
                        ):
                            state = await load_global_catalog_state(self.bot.db)
                            if state.claim_active:
                                legacy.log.info(
                                    "Global Walmart catalog discovery waiting on active durable claim "
                                    "started_at=%s retry_in_s=%s",
                                    state.last_started_at or "unknown",
                                    GLOBAL_DISCOVERY_BUSY_RETRY_SECONDS,
                                )
                            self._last_claim_busy_log_monotonic = now
                        await asyncio.sleep(GLOBAL_DISCOVERY_BUSY_RETRY_SECONDS)
                        continue

                    self._catalog_active = True
                    self._runtime_phase = (
                        "global_catalog_discovery:"
                        f"routes={claim.start_index + 1}-"
                        f"{claim.start_index + len(claim.queries)}/"
                        f"{claim.total_routes}"
                    )
                    preset = legacy.HuntPreset(
                        key="global_catalog_autoscan",
                        label="Global Walmart Catalog",
                        emoji="🌐",
                        description=(
                            "Durable global item-ID discovery. The dedicated "
                            "exact worker verifies every alertable offer."
                        ),
                        queries=claim.queries,
                        min_discount=GLOBAL_DISCOVERY_MIN_DISCOUNT,
                    )
                    started = time.monotonic()
                    # Cycle deadline (Phase A3): a hung provider call aborts
                    # this discovery batch via TimeoutError. The except
                    # handler below releases the claim, so the durable
                    # cursor is not advanced and the routes are rediscovered
                    # on the next cycle.
                    async with asyncio.timeout(
                        self._catalog_discovery_timeout_seconds
                    ):
                        result = await discover_walmart_catalog_candidates(
                            requested_by="global_catalog_autoscan",
                            preset=preset,
                            db=self.bot.db,
                            min_discount=GLOBAL_DISCOVERY_MIN_DISCOUNT,
                            catalog_claim=claim,
                        )

                    completed = await complete_catalog_claim(self.bot.db, claim)
                    if not completed:
                        raise RuntimeError(
                            "global catalog claim could not be confirmed complete"
                        )
                    claim_completed = True
                    await record_worker_cycle_outcome(
                        self.bot.db,
                        "catalog",
                        ok=True,
                        claimed=len(claim.queries),
                    )
                    state = await load_global_catalog_state(self.bot.db)
                    elapsed = max(0.0, time.monotonic() - started)
                    legacy.log.info(
                        "Global Walmart catalog batch completed elapsed_s=%.1f %s • "
                        "pages=%s returned_products=%s unique_candidates=%s "
                        "usable_item_ids=%s foreground_exact_checks=0 • %s",
                        elapsed,
                        claim.summary_line(),
                        result.pages_checked,
                        result.products_checked,
                        result.unique_candidates,
                        result.candidates_with_item_id,
                        state.summary_line(total_routes=claim.total_routes),
                    )
                    self._log_global_result_notes(result.warnings)

                    fanout = await fanout_recent_exact_walmart_deals(
                        self.bot,
                        event_limit=GLOBAL_FANOUT_EVENT_LIMIT,
                    )
                    if (
                        fanout.new_events
                        or fanout.events_processed
                        or fanout.public_posts
                        or fanout.dm_sent
                    ):
                        legacy.log.info(fanout.summary_line())
                    await self._fanout_external_verified_events()
                except asyncio.CancelledError:
                    if claim is not None and not claim_completed:
                        try:
                            await asyncio.shield(
                                release_catalog_claim(
                                    self.bot.db,
                                    claim,
                                    error="CancelledError: catalog worker cancelled",
                                )
                            )
                        except Exception:
                            legacy.log.exception(
                                "Failed to release global catalog claim during cancellation"
                            )
                    raise
                except Exception as error:
                    # Only a failure before the claim completed is a failed
                    # catalog cycle. Post-completion fanout failures leave
                    # the durable cursor already advanced and are logged
                    # below, not counted against the worker.
                    if not claim_completed:
                        await record_worker_cycle_outcome(
                            self.bot.db,
                            "catalog",
                            ok=False,
                            error=f"{type(error).__name__}: {error}",
                            timed_out=isinstance(error, TimeoutError),
                        )
                    if claim is not None and not claim_completed:
                        try:
                            await release_catalog_claim(
                                self.bot.db,
                                claim,
                                error=f"{type(error).__name__}: {error}",
                            )
                        except Exception:
                            legacy.log.exception(
                                "Failed to release global catalog claim after error"
                            )
                    if claim_completed:
                        legacy.log.exception(
                            "Global Walmart catalog post-completion work failed safely; "
                            "durable cursor was already advanced"
                        )
                    else:
                        legacy.log.exception(
                            "Global Walmart catalog batch failed safely; durable cursor was not advanced"
                        )
                finally:
                    self._catalog_active = False
                    self._runtime_phase = "idle"

                await _sleep_fixed_rate(
                    cycle_started,
                    GLOBAL_DISCOVERY_INTERVAL_SECONDS,
                )
        except asyncio.CancelledError:
            return

    async def _walmart_exact_verification_worker(self) -> None:
        await self.bot.wait_until_ready()
        await asyncio.sleep(resilient.WALMART_QUEUE_INITIAL_DELAY_SECONDS)
        try:
            while True:
                cycle_started = time.monotonic()
                try:
                    await self.run_exact_worker_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    legacy.log.exception(
                        "Walmart exact-detail queue/fanout batch failed safely; queued rows remain retryable"
                    )

                await _sleep_fixed_rate(
                    cycle_started,
                    GLOBAL_EXACT_QUEUE_INTERVAL_SECONDS,
                )
        except asyncio.CancelledError:
            return

    async def run_exact_worker_cycle(self):
        """One production exact-verification + delivery cycle.

        The background worker loop calls exactly this method every
        ``GLOBAL_EXACT_QUEUE_INTERVAL_SECONDS``. End-to-end tests drive the same
        method so they exercise the real verification, classification and
        delivery chain instead of a hand-assembled imitation of it.
        """

        try:
            self._exact_active = True
            self._runtime_phase = "exact_verification_queue"
            # Quota pause (Phase A3): defer the batch, drop no rows, crash
            # nothing. Claimed rows stay queued; the next cycle retries them
            # once the quota window rolls over. A pause is deliberately not
            # recorded as a cycle failure.
            try:
                quota = walmart_quota_snapshot()
            except Exception:
                quota = None
            if quota is not None and not quota.allowed:
                legacy.log.info(
                    "Walmart exact worker paused by quota: %s",
                    quota.reason,
                )
                return ExactQueueRuntimeResult()
            try:
                # Cycle deadline (Phase A3): a hung provider call aborts
                # this batch via TimeoutError. The caller (the worker loop)
                # catches it, logs, and runs the next scheduled cycle; the
                # worker task itself survives. Leased rows keep their lease
                # until it expires and are then claimable again.
                async with asyncio.timeout(self._exact_cycle_timeout_seconds):
                    result = await process_actionable_walmart_exact_queue_batch(
                        self.bot.db,
                        provider=provider_registry.get("walmart"),
                        limit=GLOBAL_EXACT_QUEUE_BATCH_SIZE,
                        concurrency=GLOBAL_EXACT_QUEUE_CONCURRENCY,
                        min_discount=GLOBAL_DISCOVERY_MIN_DISCOUNT,
                    )
            except Exception as error:
                await record_worker_cycle_outcome(
                    self.bot.db,
                    "exact",
                    ok=False,
                    error=f"{type(error).__name__}: {error}",
                    timed_out=isinstance(error, TimeoutError),
                )
                raise
            await record_worker_cycle_outcome(
                self.bot.db,
                "exact",
                ok=True,
                api_price_missing=result.api_price_missing,
                claimed=result.claimed,
            )
            now = time.monotonic()
            health_due = (
                now - self._last_queue_health_log_monotonic
                >= resilient.WALMART_QUEUE_HEALTH_LOG_INTERVAL_SECONDS
            )
            should_log = (
                bool(result.claimed)
                or bool(result.terminal_quarantined)
                or bool(result.terminal_rearmed)
                or health_due
            )
            if should_log:
                if health_due:
                    pressure = await load_walmart_exact_queue_pressure(
                        self.bot.db
                    )
                    legacy.log.info(
                        "%s • %s",
                        result.summary_line(),
                        bounded_pressure_summary(pressure),
                    )
                    self._last_queue_health_log_monotonic = now
                else:
                    legacy.log.info(result.summary_line())

            # Short-lived, exact-verified low-price offers take the
            # fast delivery lane before ordinary markdown backlogs.
            # This reuses the same sender, receipts, budgets and proof
            # gates, without a second poller or any extra API requests.
            try:
                await fanout_recent_extreme_walmart_prices(self.bot)
            except asyncio.CancelledError:
                raise
            except Exception:
                legacy.log.exception("Optional extreme-price alert lane failed")
            fanout = await fanout_recent_exact_walmart_deals(
                self.bot,
                event_limit=GLOBAL_FANOUT_EVENT_LIMIT,
            )
            if (
                fanout.new_events
                or fanout.events_processed
                or fanout.public_posts
                or fanout.dm_sent
                or (health_due and fanout.exact_cards)
            ):
                legacy.log.info(fanout.summary_line())
            await self._fanout_external_verified_events()
            await self._run_walmart_post_fanout_maintenance()
            # Retire Discord posts whose offer has ended (self-paced: at most
            # once per 10 minutes and one batched lookup per sweep).
            try:
                await sweep_posted_walmart_deals(
                    self.bot,
                    provider=provider_registry.get("walmart"),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                legacy.log.exception("Posted-deal expiry sweep failed safely")
            return result
        finally:
            self._exact_active = False
            self._runtime_phase = "idle"

    async def _event_loop_watchdog(self) -> None:
        expected = time.monotonic() + resilient.EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS
        try:
            while True:
                await asyncio.sleep(resilient.EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS)
                now = time.monotonic()
                lag = max(0.0, now - expected)
                expected = now + resilient.EVENT_LOOP_WATCHDOG_INTERVAL_SECONDS
                if lag >= resilient.EVENT_LOOP_LAG_WARNING_SECONDS:
                    active: list[str] = []
                    if self._exact_active:
                        active.append("exact")
                    if self._catalog_active:
                        active.append("catalog")
                    if self._reconciliation_active:
                        active.append("reconciliation")
                    request_state = walmart_request_coordinator.snapshot()
                    legacy.log.warning(
                        "Event loop lag detected lag_s=%.2f threshold_s=%.2f "
                        "phase=%s active_workers=%s walmart_requests=%s",
                        lag,
                        resilient.EVENT_LOOP_LAG_WARNING_SECONDS,
                        self._runtime_phase,
                        ",".join(active) or "none",
                        request_state,
                    )
        except asyncio.CancelledError:
            return

    async def _fanout_external_verified_events(self) -> None:
        result = await fanout_verified_retailer_events(
            self.bot,
            event_limit=GLOBAL_FANOUT_EVENT_LIMIT,
        )
        if result.events_claimed or result.public_posts or result.dm_sent:
            legacy.log.info(result.summary_line())
        # The HP watcher shares this database; its silent-failure alarm
        # rides the same cadence. Best-effort by contract (never raises).
        await maybe_send_hp_watcher_alarm(self.bot, self.bot.db)
        # WAL truncate checkpoint + size guard ride the same cadence;
        # the checkpoint self-throttles to its own interval inside.
        await maybe_maintain_wal(self.bot, self.bot.db)
        # Once-daily HP proof line; date-dedup lives inside.
        await maybe_send_hp_daily_proof(self.bot, self.bot.db)

    async def _run_walmart_post_fanout_maintenance(self) -> None:
        """Run bounded retention only when no other fanout owner is active."""

        # Catalog and reconciliation both invoke the same Walmart/external fanout
        # paths. Their fanout calls return early to another caller when the shared
        # fanout lock is occupied, so the exact worker must not mistake that early
        # return for "fanout finished" and start maintenance underneath the owner.
        if self._catalog_active or self._reconciliation_active:
            return

        try:
            event_rows, decision_rows = await maybe_prune_global_deal_event_storage_bounded(
                self.bot.db
            )
            queue_cleanup = await maybe_prune_walmart_exact_queue_bounded(
                self.bot.db.require_conn()
            )
            if event_rows or decision_rows or queue_cleanup.deleted:
                legacy.log.info(
                    "Walmart post-fanout maintenance events=%s decisions=%s "
                    "exact_queue=%s expired=%s overflow=%s",
                    event_rows,
                    decision_rows,
                    queue_cleanup.deleted,
                    queue_cleanup.expired_selected,
                    queue_cleanup.overflow_selected,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            # Maintenance must never turn a successful verification/fanout cycle
            # into a failed deal-delivery cycle. Bounded cleaners retry later.
            legacy.log.exception(
                "Walmart post-fanout maintenance failed safely"
            )

    def _log_global_result_notes(self, warnings) -> None:
        for warning in tuple(warnings or ()):
            detail = legacy.clean_log_text(warning)
            if not detail:
                continue
            lowered = detail.lower()
            if any(
                marker in lowered
                for marker in (
                    "exact-detail queue",
                    "catalog discovery-only pass",
                )
            ):
                legacy.log.info(
                    "Global Walmart catalog note detail=%s",
                    detail,
                )


async def _sleep_fixed_rate(started: float, interval_seconds: float) -> None:
    elapsed = max(0.0, time.monotonic() - float(started))
    delay = max(
        MIN_WORKER_YIELD_SECONDS,
        float(interval_seconds) - elapsed,
    )
    await asyncio.sleep(delay)
