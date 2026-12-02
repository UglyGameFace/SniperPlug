"""External deal-post intake: claim parsing, Tier B labelling, fanout.

Owner-approved 2026-12-01: external deal claims (a pasted post, a deal
link, a post in the deal-drops channel) enter SniperPlug with source
attribution, an extracted item, a claimed price, and a claim type.

Two tiers, exactly as approved:

* Tier A (proven, unchanged): the existing online recheck verifies the
  item and it flows through the normal proven-deal lanes.
* Tier B (community-reported): a claim the online recheck cannot confirm
  — in-store-only claims above all, since no surface available to the
  bot can observe a store-level price (probe report 2026-12-01) — may
  still be posted, but ONLY under the community-reported label rendered
  here, never in proven-deal formatting, never worded as verified.

This module is the parsing / labelling / fanout half. The watchlist half
lives in ``deal_post_watchlist``. Fanout respects the existing guild
public-alert settings (``guild_public_alert_settings``: alerts enabled +
Walmart among the guild's retailers + a configured channel) plus a
per-guild community-reports opt-out stored in its own tiny table.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sniperplug.models.deal import utc_now_iso
from sniperplug.services.discord_snowflake import snowflake_text
from sniperplug.services.public_alert_config import (
    decode_channel_id,
    ensure_public_alert_table,
)
from sniperplug.services.public_posting import normalize_retailer_key

log = logging.getLogger("sniperplug.deal_post_intake")

def _row_value(row, name: str, index: int):  # noqa: ANN001, ANN202
    """Read a column by name, falling back to position.

    The production Turso process-isolated connection returns dict-like
    rows that reject integer indexing (KeyError), while aiosqlite rows
    accept both. Name-first works on every backend this bot uses.
    """

    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        pass
    try:
        return row[index]
    except Exception:  # noqa: BLE001
        return None


# The Tier B label. Verbatim wording lives in these constants and in
# ``render_community_report``; tests pin the exact strings.
COMMUNITY_REPORT_HEADER = "⚠️ **Community-reported — not verified by SniperPlug**"
COMMUNITY_REPORT_FOOTER = (
    "SniperPlug cannot check in-store prices, so treat this as a tip, "
    "not a proven deal."
)

_PRICE_RE = re.compile(r"\$(\d{1,6}(?:,\d{3})*(?:\.\d{2})?)")
_IN_STORE_MARKERS = (
    "in-store",
    "in store",
    "open-box",
    "open box",
    "clearance",
    "store only",
    "in-store only",
    "pickup only",
)
# Words near a price that mark it as the ONLINE price, not the claim.
_ONLINE_HINT_WORDS = ("online", "costs", "reg.", "regular", "list", "was $")

# Shortlinks whose redirect target carries the Walmart item (the missed
# 2026-12-01 deal was posted as a bare pl.deal link with no item ID).
_SHORTLINK_HOSTS = ("pl.deal", "bit.ly", "tinyurl.com", "rb.gy", "t.co")
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

# A re-post of the same item + claimed price to the same guild inside
# this window is a duplicate, not a new report.
REPORT_DEDUPE_HOURS = 48


@dataclass(frozen=True)
class DealClaim:
    """One external deal claim extracted from free post text."""

    retailer: str = "walmart"
    claimed_price_cents: int | None = None
    online_hint_cents: int | None = None
    claim_type: str = "online"  # "in_store" | "online"
    source: str = ""


def _price_cents(raw: str) -> int:
    return int(round(float(raw.replace(",", "")) * 100))


def parse_deal_claim(content: str, *, source: str = "") -> DealClaim:
    """Extract claimed price, online-price hint, and claim type.

    Deterministic rules (pinned by tests): a ``$`` amount whose preceding
    ~40 characters mention an online/list context ("online", "costs",
    "was $", ...) is the online hint; the first remaining amount is the
    claimed price. In-store markers anywhere in the text make the claim
    an in-store claim.
    """

    text = content or ""
    lowered = text.lower()
    amounts: list[tuple[int, int]] = []  # (start index, cents)
    for match in _PRICE_RE.finditer(text):
        amounts.append((match.start(), _price_cents(match.group(1))))

    online_hint: int | None = None
    claimed: int | None = None
    for start, cents in amounts:
        window = lowered[max(0, start - 40) : start]
        if any(hint in window for hint in _ONLINE_HINT_WORDS):
            if online_hint is None:
                online_hint = cents
            continue
        if claimed is None:
            claimed = cents

    claim_type = (
        "in_store"
        if any(marker in lowered for marker in _IN_STORE_MARKERS)
        else "online"
    )
    retailer = "walmart"
    for name in ("target", "home depot", "best buy", "amazon"):
        if name in lowered and "walmart" not in lowered:
            retailer = name.replace(" ", "_")
            break
    return DealClaim(
        retailer=retailer,
        claimed_price_cents=claimed,
        online_hint_cents=online_hint,
        claim_type=claim_type,
        source=source,
    )


_BARE_SHORTLINK_RE = re.compile(
    r"(?:^|\s)((?:pl\.deal|bit\.ly|tinyurl\.com|rb\.gy|t\.co)/[^\s<>\"')]+)",
    re.IGNORECASE,
)


def extract_shortlinks(content: str) -> list[str]:
    """Return shortlink URLs (pl.deal & friends) found in the text.

    Handles both full ``https://pl.deal/...`` links and the bare
    ``pl.deal/...`` shape social apps render as link text.
    """

    found: list[str] = []
    for match in _URL_RE.finditer(content or ""):
        url = match.group(0).rstrip(".,!?;:")
        host = re.sub(r"^https?://", "", url, flags=re.IGNORECASE).split("/")[0]
        host = host.lower().removeprefix("www.")
        if host in _SHORTLINK_HOSTS and url not in found:
            found.append(url)
    for match in _BARE_SHORTLINK_RE.finditer(content or ""):
        url = "https://" + match.group(1).rstrip(".,!?;:")
        if url not in found:
            found.append(url)
    return found


def money(cents: int | None) -> str:
    if cents is None:
        return "unknown"
    return f"${cents / 100:,.2f}"


def render_community_report(
    *,
    title: str,
    claimed_price_cents: int | None,
    claim_type: str,
    source: str,
    online_price_cents: int | None,
    retailer_label: str = "Walmart",
) -> str:
    """The Tier B message, exactly as members see it. Plain text, no embed."""

    where = "in-store" if claim_type == "in_store" else "online"
    lines = [
        COMMUNITY_REPORT_HEADER,
        (
            f"{title} — claimed {money(claimed_price_cents)} {where} at "
            f"{retailer_label} (reported by {source or 'a community member'}). "
            f"Online price right now: {money(online_price_cents)}."
        ),
        COMMUNITY_REPORT_FOOTER,
    ]
    return "\n".join(lines)


# --- per-guild opt-out -----------------------------------------------------

OPTOUT_TABLE = "guild_community_report_optout"


async def ensure_community_report_tables(db: Any) -> None:
    conn = db.require_conn()
    await conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {OPTOUT_TABLE} (
            guild_id TEXT PRIMARY KEY,
            opted_out INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS deal_post_community_reports (
            item_id TEXT NOT NULL,
            guild_id TEXT NOT NULL,
            claimed_price_cents INTEGER,
            posted_at TEXT NOT NULL,
            PRIMARY KEY (item_id, guild_id, claimed_price_cents)
        )
        """
    )
    await conn.commit()


async def community_reports_allowed(db: Any, guild_id: int) -> bool:
    """Default on; a guild opts out explicitly (staff decision)."""

    await ensure_community_report_tables(db)
    conn = db.require_conn()
    cursor = await conn.execute(
        f"SELECT opted_out FROM {OPTOUT_TABLE} WHERE guild_id = ?",
        (snowflake_text(guild_id),),
    )
    row = await cursor.fetchone()
    if row is None:
        return True
    return not bool(_row_value(row, "opted_out", 0))


async def set_community_reports_allowed(
    db: Any, guild_id: int, allowed: bool
) -> None:
    await ensure_community_report_tables(db)
    conn = db.require_conn()
    await conn.execute(
        f"INSERT INTO {OPTOUT_TABLE} (guild_id, opted_out, updated_at) "
        "VALUES (?, ?, ?) ON CONFLICT(guild_id) DO UPDATE SET "
        "opted_out = excluded.opted_out, updated_at = excluded.updated_at",
        (snowflake_text(guild_id), int(not allowed), utc_now_iso()),
    )
    await conn.commit()


# --- fanout -----------------------------------------------------------------


async def _already_reported(
    db: Any,
    *,
    item_id: str,
    guild_id: int,
    claimed_price_cents: int | None,
    now: datetime,
) -> bool:
    conn = db.require_conn()
    cursor = await conn.execute(
        "SELECT posted_at FROM deal_post_community_reports "
        "WHERE item_id = ? AND guild_id = ? AND claimed_price_cents IS ?",
        (item_id, snowflake_text(guild_id), claimed_price_cents),
    )
    row = await cursor.fetchone()
    if row is None:
        return False
    try:
        posted_at = datetime.fromisoformat(str(_row_value(row, "posted_at", 0)))
    except ValueError:
        return False
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return now - posted_at < timedelta(hours=REPORT_DEDUPE_HOURS)


async def _record_report(
    db: Any,
    *,
    item_id: str,
    guild_id: int,
    claimed_price_cents: int | None,
    now: datetime,
) -> None:
    conn = db.require_conn()
    await conn.execute(
        "INSERT INTO deal_post_community_reports "
        "(item_id, guild_id, claimed_price_cents, posted_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(item_id, guild_id, claimed_price_cents) DO UPDATE SET "
        "posted_at = excluded.posted_at",
        (item_id, snowflake_text(guild_id), claimed_price_cents, now.isoformat()),
    )
    await conn.commit()


async def fanout_community_report(
    bot: Any,
    db: Any,
    *,
    item_id: str,
    text: str,
    claimed_price_cents: int | None,
    retailer: str = "walmart",
    now: datetime | None = None,
) -> list[int]:
    """Post the Tier B text to every eligible guild's alert channel.

    Eligible = the guild's existing public alerts are enabled, Walmart
    is among its retailers, a channel is configured, the guild has not
    opted out of community reports, and this item+claim was not already
    reported to that guild inside the dedupe window. Returns the guild
    IDs posted to. Plain-text sends only — Tier B never uses the
    proven-deal card/embed formatting.
    """

    if db is None or bot is None:
        return []
    now = now or datetime.now(timezone.utc)
    await ensure_public_alert_table(db)
    await ensure_community_report_tables(db)
    conn = db.require_conn()
    cursor = await conn.execute(
        "SELECT guild_id, retailers_json, channel_id "
        "FROM guild_public_alert_settings WHERE enabled = 1"
    )
    rows = await cursor.fetchall()
    wanted = normalize_retailer_key(retailer)
    posted: list[int] = []
    for row in rows:
        try:
            guild_id = int(str(_row_value(row, "guild_id", 0)))
        except (TypeError, ValueError):
            continue
        try:
            retailers = {
                normalize_retailer_key(value)
                for value in json.loads(_row_value(row, "retailers_json", 1) or "[]")
            }
        except Exception:
            continue
        if wanted not in retailers:
            continue
        channel_id = decode_channel_id(_row_value(row, "channel_id", 2))
        if channel_id is None:
            continue
        if not await community_reports_allowed(db, guild_id):
            continue
        if await _already_reported(
            db,
            item_id=item_id,
            guild_id=guild_id,
            claimed_price_cents=claimed_price_cents,
            now=now,
        ):
            continue
        channel = None
        get_channel = getattr(bot, "get_channel", None)
        if callable(get_channel):
            channel = get_channel(channel_id)
        if channel is None:
            fetch_channel = getattr(bot, "fetch_channel", None)
            if callable(fetch_channel):
                try:
                    channel = await fetch_channel(channel_id)
                except Exception:
                    channel = None
        if channel is None:
            continue
        try:
            await channel.send(text)
        except Exception as error:  # noqa: BLE001 - one guild must not drop the rest.
            log.warning(
                "Community report send failed guild=%s item=%s: %s",
                guild_id,
                item_id,
                error,
            )
            continue
        await _record_report(
            db,
            item_id=item_id,
            guild_id=guild_id,
            claimed_price_cents=claimed_price_cents,
            now=now,
        )
        posted.append(guild_id)
    return posted
