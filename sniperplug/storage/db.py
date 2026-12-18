from __future__ import annotations

import asyncio
import inspect
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

import aiosqlite

from sniperplug.models.deal import NormalizedDeal, utc_now_iso
from sniperplug.services.routing import DEFAULT_ROUTE
from sniperplug.storage.local_sqlite import (
    is_database_locked_error,
    locked_events_path_for,
    record_database_locked_event,
)

# Catalog batches persist through the bulk helpers below: multi-row
# statements chunked at this many rows, one commit per batch (owned by the
# caller), mirroring the exact-verification queue's bulk persistence.
CATALOG_PERSIST_CHUNK_SIZE = 25


@dataclass(frozen=True)
class BulkPersistFailure:
    """One row that failed even after the per-row chunk fallback."""

    index: int
    product_key: str
    error: Exception


@dataclass(frozen=True)
class BulkPersistResult:
    rows: int = 0
    statements: int = 0
    failures: tuple[BulkPersistFailure, ...] = ()


_PRODUCT_IDENTITY_COLUMNS = (
    "retailer",
    "product_key",
    "product_id",
    "sku",
    "upc",
    "model",
    "title",
    "brand",
    "canonical_url",
    "image_url",
    "last_seen_price",
    "last_seen_at",
    "created_at",
    "updated_at",
)

_PRICE_OBSERVATION_COLUMNS = (
    "observation_id",
    "retailer",
    "product_key",
    "product_id",
    "sku",
    "upc",
    "store_id",
    "zip_code",
    "title",
    "product_url",
    "current_price",
    "reference_price",
    "reference_source",
    "source_key",
    "observed_at",
)


def _product_identity_insert_sql(row_count: int) -> str:
    values = ",".join(
        "(" + ",".join("?" for _ in _PRODUCT_IDENTITY_COLUMNS) + ")"
        for _ in range(row_count)
    )
    return f"""
        INSERT INTO product_identity ({", ".join(_PRODUCT_IDENTITY_COLUMNS)})
        VALUES {values}
        ON CONFLICT(retailer, product_key) DO UPDATE SET
            product_id = COALESCE(excluded.product_id, product_identity.product_id),
            sku = COALESCE(excluded.sku, product_identity.sku),
            upc = COALESCE(excluded.upc, product_identity.upc),
            model = COALESCE(excluded.model, product_identity.model),
            title = COALESCE(excluded.title, product_identity.title),
            brand = COALESCE(excluded.brand, product_identity.brand),
            canonical_url = COALESCE(excluded.canonical_url, product_identity.canonical_url),
            image_url = COALESCE(excluded.image_url, product_identity.image_url),
            last_seen_price = COALESCE(excluded.last_seen_price, product_identity.last_seen_price),
            last_seen_at = excluded.last_seen_at,
            updated_at = excluded.updated_at
        """


def _price_observation_insert_sql(row_count: int) -> str:
    values = ",".join(
        "(" + ",".join("?" for _ in _PRICE_OBSERVATION_COLUMNS) + ")"
        for _ in range(row_count)
    )
    return f"""
        INSERT INTO price_observations ({", ".join(_PRICE_OBSERVATION_COLUMNS)})
        VALUES {values}
        """


def _product_identity_row(item: Mapping[str, Any]) -> tuple[Any, ...]:
    """Build the exact parameter tuple upsert_product_identity writes."""

    now = utc_now_iso()
    last_seen_price = item.get("last_seen_price")
    return (
        item.get("retailer"),
        item.get("product_key"),
        item.get("product_id"),
        item.get("sku"),
        item.get("upc"),
        item.get("model"),
        item.get("title"),
        item.get("brand"),
        item.get("canonical_url"),
        item.get("image_url"),
        last_seen_price,
        now if last_seen_price is not None else None,
        now,
        now,
    )


def _price_observation_row(item: Mapping[str, Any]) -> tuple[Any, ...]:
    """Build the exact parameter tuple record_price_observation writes."""

    return (
        uuid4().hex,
        item.get("retailer"),
        item.get("product_key"),
        item.get("product_id"),
        item.get("sku"),
        item.get("upc"),
        item.get("store_id"),
        item.get("zip_code"),
        item.get("title"),
        item.get("product_url"),
        item.get("current_price"),
        item.get("reference_price"),
        item.get("reference_source"),
        item.get("source_key"),
        utc_now_iso(),
    )


class _LibsqlAsyncCursor:
    def __init__(self, rows: list[Any] | None = None, columns: list[str] | None = None):
        self._rows_cache: list[Any] = rows or []
        self._columns_cache: list[str] = columns or []

    @classmethod
    def from_result(cls, result: Any) -> "_LibsqlAsyncCursor":
        columns = cls._extract_columns(result)
        raw_rows = cls._result_rows(result)
        cursor = cls(rows=[], columns=columns)
        cursor._rows_cache = [cursor._normalize_row(row) for row in raw_rows]
        return cursor

    async def fetchone(self) -> Any | None:
        rows = await self.fetchall()
        return rows[0] if rows else None

    async def fetchall(self) -> list[Any]:
        return list(self._rows_cache)

    @staticmethod
    def _result_rows(result: Any) -> list[Any]:
        if result is None:
            return []
        if hasattr(result, "fetchall"):
            try:
                return list(result.fetchall())
            except Exception:
                # DDL/PRAGMA/write statements may not expose row fetching.
                return []
        rows = getattr(result, "rows", None)
        if rows is not None:
            return list(rows)
        return []

    @staticmethod
    def _extract_columns(result: Any) -> list[str]:
        if result is None:
            return []

        description = getattr(result, "description", None)
        if description:
            columns: list[str] = []
            for item in description:
                if isinstance(item, (tuple, list)) and item:
                    columns.append(str(item[0]))
                else:
                    columns.append(str(getattr(item, "name", item)))
            return columns

        columns = getattr(result, "columns", None)
        if callable(columns):
            columns = columns()
        if columns:
            return [str(column) for column in columns]
        return []

    def _normalize_row(self, row: Any) -> Any:
        if isinstance(row, dict):
            return row

        keys = getattr(row, "keys", None)
        if callable(keys):
            try:
                return {str(key): row[key] for key in keys()}
            except Exception:
                pass

        columns = self._columns_cache
        if columns:
            try:
                return {columns[index]: row[index] for index in range(min(len(columns), len(row)))}
            except Exception:
                pass

        return row


class _LibsqlAsyncConnection:
    def __init__(self, conn: Any, *, database: str = "", auth_token: str = ""):
        self.conn = conn
        self.database = database
        self.auth_token = auth_token
        self._lock = asyncio.Lock()

    @staticmethod
    def _is_retryable_libsql_stream_error(exc: Exception) -> bool:
        text = str(exc).lower()
        retry_terms = (
            "stream not found",
            "stream already in use",
            "closed stream",
            "stream closed",
            "bad gateway",
            "status=502",
            "http 502",
            "connect to upstream failed",
            "option::unwrap",
            "called `option::unwrap()`",
            "called 'option::unwrap()'",
            "none value",
        )
        return "hrana" in text and any(term in text for term in retry_terms)

    def _connect_sync(self) -> Any:
        if not self.database or not self.auth_token:
            raise RuntimeError("Cannot reconnect Turso/libsql connection: missing database URL or auth token.")
        import libsql

        return libsql.connect(database=self.database, auth_token=self.auth_token)

    def _close_sync(self) -> None:
        close = getattr(self.conn, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    def _reconnect_sync(self) -> None:
        self._close_sync()
        self.conn = self._connect_sync()
        try:
            self.conn.execute("PRAGMA foreign_keys=ON;")
        except Exception:
            # Not fatal for remote libsql; real statements will surface errors.
            pass

    def _execute_sync(self, sql: str, params: tuple[Any, ...] | list[Any] | None = None) -> _LibsqlAsyncCursor:
        if params is None:
            result = self.conn.execute(sql)
        else:
            result = self.conn.execute(sql, tuple(params))

        # Critical: consume result rows immediately while the connection lock is held.
        # Do not return a live remote stream to be fetched later.
        return _LibsqlAsyncCursor.from_result(result)

    async def execute(self, sql: str, params: tuple[Any, ...] | list[Any] | None = None) -> _LibsqlAsyncCursor:
        def run() -> _LibsqlAsyncCursor:
            try:
                return self._execute_sync(sql, params)
            except Exception as exc:
                if self._is_retryable_libsql_stream_error(exc):
                    self._reconnect_sync()
                    return self._execute_sync(sql, params)
                raise

        async with self._lock:
            global _LIBSQL_OPERATION_LOCK
            try:
                lock = _LIBSQL_OPERATION_LOCK
            except NameError:
                _LIBSQL_OPERATION_LOCK = asyncio.Lock()
                lock = _LIBSQL_OPERATION_LOCK

            async with lock:
                last_exc = None
                for attempt in range(3):
                    try:
                        return await asyncio.to_thread(run)
                    except ValueError as exc:
                        if not self._is_retryable_libsql_stream_error(exc):
                            raise
                        last_exc = exc

                        for reconnect_name in ("_reconnect_sync", "reconnect", "_reconnect"):
                            reconnect = getattr(self, reconnect_name, None)
                            if reconnect is None:
                                continue
                            try:
                                result = reconnect()
                                if inspect.isawaitable(result):
                                    await result
                                break
                            except Exception:
                                pass

                        await asyncio.sleep(0.35 * (attempt + 1))

                raise last_exc

    async def executescript(self, script: str) -> None:
        for statement in _split_sql_script(script):
            await self.execute(statement)

    async def commit(self) -> None:
        commit = getattr(self.conn, "commit", None)
        if not callable(commit):
            return

        def run() -> None:
            try:
                commit()
            except Exception as exc:
                if self._is_retryable_libsql_stream_error(exc):
                    self._reconnect_sync()
                    new_commit = getattr(self.conn, "commit", None)
                    if callable(new_commit):
                        new_commit()
                    return
                raise

        async with self._lock:
            await asyncio.to_thread(run)

    async def close(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._close_sync)


class _LockedEventConnection:
    """Capture-only wrapper around the local aiosqlite connection.

    Every runtime (bot, HP watcher, Target watcher, OCR reader) funnels
    through ``Database.connect`` and then works through the object
    ``require_conn`` returns, so wrapping that one object sees every
    statement on the local SQLite file. When sqlite reports "database is
    locked", the wrapper appends a durable record (see
    ``storage/local_sqlite.py``) and re-raises the original error
    untouched — no retry, abort, or cursor behavior changes. All other
    attribute access delegates to the wrapped connection.
    """

    _OWN_ATTRS = frozenset({"_conn", "_record_path"})

    def __init__(self, conn: Any, record_path: Path) -> None:
        object.__setattr__(self, "_conn", conn)
        object.__setattr__(self, "_record_path", record_path)

    def __getattr__(self, name: str) -> Any:
        if name in _LockedEventConnection._OWN_ATTRS:
            raise AttributeError(name)
        return getattr(object.__getattribute__(self, "_conn"), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in _LockedEventConnection._OWN_ATTRS:
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_conn"), name, value)

    def _capture(self, operation: str, sql: str | None, exc: Exception) -> None:
        if is_database_locked_error(exc):
            record_database_locked_event(
                object.__getattribute__(self, "_record_path"),
                operation=operation,
                sql=sql,
                exc=exc,
            )

    async def execute(
        self, sql: str, params: tuple[Any, ...] | list[Any] | None = None
    ) -> Any:
        try:
            if params is None:
                return await self._conn.execute(sql)
            return await self._conn.execute(sql, params)
        except Exception as exc:
            self._capture("execute", sql, exc)
            raise

    async def executemany(
        self, sql: str, params: Iterable[Any]
    ) -> Any:
        try:
            return await self._conn.executemany(sql, params)
        except Exception as exc:
            self._capture("executemany", sql, exc)
            raise

    async def executescript(self, script: str) -> Any:
        try:
            return await self._conn.executescript(script)
        except Exception as exc:
            self._capture("executescript", script, exc)
            raise

    async def commit(self) -> Any:
        try:
            return await self._conn.commit()
        except Exception as exc:
            self._capture("commit", None, exc)
            raise


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn: Any | None = None
        self.backend = "sqlite"

    async def connect(self) -> None:
        turso_url = os.getenv("TURSO_DATABASE_URL", "").strip() or os.getenv("LIBSQL_URL", "").strip()
        turso_token = os.getenv("TURSO_AUTH_TOKEN", "").strip() or os.getenv("LIBSQL_AUTH_TOKEN", "").strip()
        if turso_url or turso_token:
            if not turso_url or not turso_token:
                raise RuntimeError("Turso database config is incomplete. Set both TURSO_DATABASE_URL and TURSO_AUTH_TOKEN.")
            try:
                import libsql
            except ImportError as exc:
                raise RuntimeError("Turso database config is present, but Python package 'libsql' is not installed.") from exc
            self.conn = _LibsqlAsyncConnection(libsql.connect(database=turso_url, auth_token=turso_token), database=turso_url, auth_token=turso_token)
            self.backend = "turso"
            await self.conn.execute("PRAGMA foreign_keys=ON;")
            await self.conn.commit()
            return

        db_path = Path(self.path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(db_path.as_posix())
        self.conn.row_factory = aiosqlite.Row
        # PRAGMA journal_mode RETURNS a row ("wal"), so its cursor must be
        # fully consumed: an unconsumed statement stays active on the
        # connection, and the first real COMMIT after it fails with
        # "cannot commit transaction - SQL statements in progress"
        # whenever the cursor object has not been garbage-collected yet.
        # That GC race made the consolidation announcement test fail
        # intermittently in CI (root-caused 2026-11-23): this discarded
        # cursor stayed open until the public-alert migration's marker
        # insert tried the first transactional commit. Consuming the
        # result completes the statement deterministically.
        journal_cursor = await self.conn.execute("PRAGMA journal_mode=WAL;")
        await journal_cursor.fetchall()
        await self.conn.execute("PRAGMA foreign_keys=ON;")
        await self.conn.commit()
        # From here on every statement funnels through the capture wrapper
        # so a "database is locked" failure leaves a durable record.
        self.conn = _LockedEventConnection(
            self.conn, locked_events_path_for(db_path)
        )

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    def require_conn(self) -> Any:
        if not self.conn:
            raise RuntimeError("Database is not connected.")
        return self.conn

    async def init(self) -> None:
        conn = self.require_conn()

        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER PRIMARY KEY,
                deals_channel_id INTEGER,
                min_discount_percent REAL NOT NULL DEFAULT 40,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS guild_alert_channels (
                guild_id INTEGER NOT NULL,
                route TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, route)
            );

            CREATE TABLE IF NOT EXISTS deals (
                deal_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                retailer TEXT NOT NULL,
                title TEXT NOT NULL,
                product_url TEXT NOT NULL,
                image_url TEXT,
                current_price REAL,
                typical_price REAL,
                discount_percent REAL,
                savings_amount REAL,
                asin TEXT,
                sku TEXT,
                upc TEXT,
                seller_name TEXT,
                fulfilled_by_amazon INTEGER,
                fulfillment_type TEXT,
                condition TEXT,
                availability_message TEXT,
                is_possible_price_error INTEGER NOT NULL,
                is_ymmv INTEGER NOT NULL,
                risk_level TEXT NOT NULL,
                confidence_score INTEGER NOT NULL,
                risk_flags_json TEXT NOT NULL,
                alert_tags_json TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                last_checked_at TEXT NOT NULL,
                expires_at TEXT
            );

            CREATE TABLE IF NOT EXISTS saved_deals (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                deal_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id, deal_id)
            );

            CREATE TABLE IF NOT EXISTS dead_reports (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                deal_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id, deal_id)
            );

            CREATE TABLE IF NOT EXISTS clearance_seeds (
                seed_id TEXT PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                created_by INTEGER NOT NULL,
                retailer TEXT NOT NULL,
                title TEXT NOT NULL,
                sku TEXT,
                upc TEXT,
                product_url TEXT,
                store_id TEXT,
                zip_code TEXT,
                observed_price REAL,
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS price_observations (
                observation_id TEXT PRIMARY KEY,
                retailer TEXT NOT NULL,
                product_key TEXT NOT NULL,
                product_id TEXT,
                sku TEXT,
                upc TEXT,
                store_id TEXT,
                zip_code TEXT,
                title TEXT,
                product_url TEXT,
                current_price REAL NOT NULL,
                reference_price REAL,
                reference_source TEXT,
                source_key TEXT,
                observed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS provider_response_cache (
                provider TEXT NOT NULL,
                cache_key TEXT NOT NULL,
                request_json TEXT,
                response_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                PRIMARY KEY (provider, cache_key)
            );

            CREATE TABLE IF NOT EXISTS product_identity (
                retailer TEXT NOT NULL,
                product_key TEXT NOT NULL,
                product_id TEXT,
                sku TEXT,
                upc TEXT,
                model TEXT,
                title TEXT,
                brand TEXT,
                canonical_url TEXT,
                image_url TEXT,
                last_seen_price REAL,
                last_seen_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (retailer, product_key)
            );

            CREATE TABLE IF NOT EXISTS alert_dedupe (
                guild_id INTEGER NOT NULL,
                retailer TEXT NOT NULL,
                product_key TEXT NOT NULL,
                alert_key TEXT NOT NULL,
                channel_id INTEGER,
                message_id INTEGER,
                current_price REAL,
                threshold_price REAL,
                posted_at TEXT NOT NULL,
                expires_at TEXT,
                PRIMARY KEY (guild_id, retailer, product_key, alert_key)
            );

            CREATE TABLE IF NOT EXISTS store_cache (
                retailer TEXT NOT NULL,
                zip_code TEXT NOT NULL,
                store_id TEXT NOT NULL,
                label TEXT,
                address TEXT,
                city TEXT,
                state TEXT,
                distance REAL,
                url TEXT,
                source TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT,
                PRIMARY KEY (retailer, zip_code, store_id)
            );

            CREATE TABLE IF NOT EXISTS scan_result_cache (
                scan_key TEXT PRIMARY KEY,
                retailer TEXT NOT NULL,
                query TEXT,
                request_json TEXT,
                results_json TEXT NOT NULL,
                total_results INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scan_runs (
                scan_id TEXT PRIMARY KEY,
                guild_id INTEGER,
                user_id INTEGER,
                retailer TEXT,
                query TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_ms INTEGER,
                provider_calls INTEGER NOT NULL DEFAULT 0,
                cache_hits INTEGER NOT NULL DEFAULT 0,
                cache_misses INTEGER NOT NULL DEFAULT 0,
                results_found INTEGER NOT NULL DEFAULT 0,
                cards_posted INTEGER NOT NULL DEFAULT 0,
                errors_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'running'
            );

            CREATE TABLE IF NOT EXISTS query_performance_memory (
                guild_id INTEGER NOT NULL,
                retailer TEXT NOT NULL,
                query TEXT NOT NULL,
                scans INTEGER NOT NULL DEFAULT 0,
                returned_products INTEGER NOT NULL DEFAULT 0,
                verified_hits INTEGER NOT NULL DEFAULT 0,
                review_hits INTEGER NOT NULL DEFAULT 0,
                blocked_hits INTEGER NOT NULL DEFAULT 0,
                avg_discount REAL NOT NULL DEFAULT 0,
                score REAL NOT NULL DEFAULT 0,
                last_success_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, retailer, query)
            );

            CREATE TABLE IF NOT EXISTS deal_route_memory (
                guild_id INTEGER NOT NULL,
                retailer TEXT NOT NULL,
                route_query TEXT NOT NULL,
                scans INTEGER NOT NULL DEFAULT 0,
                returned_products INTEGER NOT NULL DEFAULT 0,
                verified_hits INTEGER NOT NULL DEFAULT 0,
                review_hits INTEGER NOT NULL DEFAULT 0,
                flip_hits INTEGER NOT NULL DEFAULT 0,
                blocked_hits INTEGER NOT NULL DEFAULT 0,
                last_score REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, retailer, route_query)
            );

            CREATE INDEX IF NOT EXISTS idx_guild_alert_channels_guild ON guild_alert_channels(guild_id);
            CREATE INDEX IF NOT EXISTS idx_deals_retailer ON deals(retailer);
            CREATE INDEX IF NOT EXISTS idx_deals_discount ON deals(discount_percent);
            CREATE INDEX IF NOT EXISTS idx_deals_last_checked ON deals(last_checked_at);
            CREATE INDEX IF NOT EXISTS idx_clearance_seeds_guild_retailer ON clearance_seeds(guild_id, retailer);
            CREATE INDEX IF NOT EXISTS idx_clearance_seeds_sku ON clearance_seeds(sku);
            CREATE INDEX IF NOT EXISTS idx_clearance_seeds_upc ON clearance_seeds(upc);
            CREATE INDEX IF NOT EXISTS idx_price_observations_product_store ON price_observations(retailer, product_key, store_id, observed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_price_observations_product ON price_observations(retailer, product_key, observed_at DESC);
            CREATE INDEX IF NOT EXISTS idx_provider_response_cache_expires ON provider_response_cache(expires_at);
            CREATE INDEX IF NOT EXISTS idx_product_identity_sku ON product_identity(retailer, sku);
            CREATE INDEX IF NOT EXISTS idx_product_identity_upc ON product_identity(retailer, upc);
            CREATE INDEX IF NOT EXISTS idx_alert_dedupe_product ON alert_dedupe(guild_id, retailer, product_key, posted_at DESC);
            CREATE INDEX IF NOT EXISTS idx_alert_dedupe_expires ON alert_dedupe(expires_at);
            CREATE INDEX IF NOT EXISTS idx_store_cache_zip ON store_cache(retailer, zip_code, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_scan_result_cache_expires ON scan_result_cache(expires_at);
            CREATE INDEX IF NOT EXISTS idx_scan_runs_guild_time ON scan_runs(guild_id, started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_query_performance_score ON query_performance_memory(guild_id, retailer, score DESC);
            CREATE INDEX IF NOT EXISTS idx_deal_route_memory_guild_retailer_score ON deal_route_memory(guild_id, retailer, last_score DESC);
            """
        )
        await conn.commit()

    async def set_guild_deal_channel(self, guild_id: int, channel_id: int) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO guild_settings (guild_id, deals_channel_id, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                deals_channel_id = excluded.deals_channel_id,
                updated_at = excluded.updated_at
            """,
            (guild_id, channel_id, now, now),
        )
        await self.set_alert_route(guild_id, DEFAULT_ROUTE, channel_id, commit=False)
        await conn.commit()

    async def get_guild_deal_channel(self, guild_id: int) -> int | None:
        default_route = await self.get_alert_route(guild_id, DEFAULT_ROUTE)
        if default_route:
            return default_route

        conn = self.require_conn()
        cursor = await conn.execute("SELECT deals_channel_id FROM guild_settings WHERE guild_id = ?", (guild_id,))
        row = await cursor.fetchone()
        return int(row["deals_channel_id"]) if row and row["deals_channel_id"] else None

    async def set_alert_route(self, guild_id: int, route: str, channel_id: int, *, commit: bool = True) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO guild_alert_channels (guild_id, route, channel_id, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, route) DO UPDATE SET
                channel_id = excluded.channel_id,
                updated_at = excluded.updated_at
            """,
            (guild_id, route, channel_id, now, now),
        )
        if commit:
            await conn.commit()

    async def get_alert_route(self, guild_id: int, route: str) -> int | None:
        conn = self.require_conn()
        cursor = await conn.execute("SELECT channel_id FROM guild_alert_channels WHERE guild_id = ? AND route = ?", (guild_id, route))
        row = await cursor.fetchone()
        return int(row["channel_id"]) if row else None

    async def get_all_alert_routes(self, guild_id: int) -> dict[str, int]:
        conn = self.require_conn()
        cursor = await conn.execute("SELECT route, channel_id FROM guild_alert_channels WHERE guild_id = ? ORDER BY route", (guild_id,))
        rows = await cursor.fetchall()
        return {str(row["route"]): int(row["channel_id"]) for row in rows}

    async def resolve_alert_channel(self, guild_id: int, route: str) -> int | None:
        direct = await self.get_alert_route(guild_id, route)
        if direct:
            return direct
        return await self.get_guild_deal_channel(guild_id)

    async def upsert_deal(self, deal: NormalizedDeal) -> None:
        conn = self.require_conn()
        await conn.execute(
            """
            INSERT INTO deals (
                deal_id, source, retailer, title, product_url, image_url,
                current_price, typical_price, discount_percent, savings_amount,
                asin, sku, upc, seller_name, fulfilled_by_amazon, fulfillment_type,
                condition, availability_message, is_possible_price_error, is_ymmv,
                risk_level, confidence_score, risk_flags_json, alert_tags_json,
                first_seen_at, last_checked_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(deal_id) DO UPDATE SET
                current_price = excluded.current_price,
                typical_price = excluded.typical_price,
                discount_percent = excluded.discount_percent,
                savings_amount = excluded.savings_amount,
                seller_name = excluded.seller_name,
                fulfilled_by_amazon = excluded.fulfilled_by_amazon,
                fulfillment_type = excluded.fulfillment_type,
                condition = excluded.condition,
                availability_message = excluded.availability_message,
                is_possible_price_error = excluded.is_possible_price_error,
                is_ymmv = excluded.is_ymmv,
                risk_level = excluded.risk_level,
                confidence_score = excluded.confidence_score,
                risk_flags_json = excluded.risk_flags_json,
                alert_tags_json = excluded.alert_tags_json,
                last_checked_at = excluded.last_checked_at,
                expires_at = excluded.expires_at
            """,
            (
                deal.deal_id,
                deal.source,
                deal.retailer,
                deal.title,
                deal.product_url,
                deal.image_url,
                deal.current_price,
                deal.typical_price,
                deal.discount_percent,
                deal.savings_amount,
                deal.asin,
                deal.sku,
                deal.upc,
                deal.seller_name,
                int(deal.fulfilled_by_amazon) if deal.fulfilled_by_amazon is not None else None,
                deal.fulfillment_type,
                deal.condition,
                deal.availability_message,
                int(deal.is_possible_price_error),
                int(deal.is_ymmv),
                deal.risk_level,
                deal.confidence_score,
                json.dumps(deal.risk_flags),
                json.dumps(deal.alert_tags),
                deal.first_seen_at,
                deal.last_checked_at,
                deal.expires_at,
            ),
        )
        await conn.commit()

    async def get_provider_cache(self, provider: str, cache_key: str) -> dict[str, Any] | None:
        conn = self.require_conn()
        now = utc_now_iso()
        cursor = await conn.execute(
            """
            SELECT response_json, created_at, expires_at FROM provider_response_cache
            WHERE provider = ? AND cache_key = ? AND expires_at > ?
            """,
            (provider, cache_key, now),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {"response": json.loads(row["response_json"]), "created_at": row["created_at"], "expires_at": row["expires_at"]}

    async def set_provider_cache(self, provider: str, cache_key: str, response: Any, *, expires_at: str, request: Any | None = None) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO provider_response_cache (provider, cache_key, request_json, response_json, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, cache_key) DO UPDATE SET
                request_json = excluded.request_json,
                response_json = excluded.response_json,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (provider, cache_key, json.dumps(request) if request is not None else None, json.dumps(response), now, expires_at),
        )
        await conn.commit()

    async def set_scan_result_cache(self, scan_key: str, *, retailer: str, results: Any, expires_at: str, query: str | None = None, request: Any | None = None, total_results: int = 0) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO scan_result_cache (scan_key, retailer, query, request_json, results_json, total_results, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scan_key) DO UPDATE SET
                retailer = excluded.retailer,
                query = excluded.query,
                request_json = excluded.request_json,
                results_json = excluded.results_json,
                total_results = excluded.total_results,
                created_at = excluded.created_at,
                expires_at = excluded.expires_at
            """,
            (scan_key, retailer, query, json.dumps(request) if request is not None else None, json.dumps(results), total_results, now, expires_at),
        )
        await conn.commit()

    async def get_scan_result_cache(self, scan_key: str) -> dict[str, Any] | None:
        conn = self.require_conn()
        now = utc_now_iso()
        cursor = await conn.execute("SELECT * FROM scan_result_cache WHERE scan_key = ? AND expires_at > ?", (scan_key, now))
        row = await cursor.fetchone()
        if not row:
            return None
        data = dict(row)
        data["results"] = json.loads(data.pop("results_json"))
        data["request"] = json.loads(data["request_json"]) if data.get("request_json") else None
        return data

    async def upsert_product_identity(self, *, retailer: str, product_key: str, product_id: str | None = None, sku: str | None = None, upc: str | None = None, model: str | None = None, title: str | None = None, brand: str | None = None, canonical_url: str | None = None, image_url: str | None = None, last_seen_price: float | None = None) -> None:
        if not product_key:
            return
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO product_identity (retailer, product_key, product_id, sku, upc, model, title, brand, canonical_url, image_url, last_seen_price, last_seen_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(retailer, product_key) DO UPDATE SET
                product_id = COALESCE(excluded.product_id, product_identity.product_id),
                sku = COALESCE(excluded.sku, product_identity.sku),
                upc = COALESCE(excluded.upc, product_identity.upc),
                model = COALESCE(excluded.model, product_identity.model),
                title = COALESCE(excluded.title, product_identity.title),
                brand = COALESCE(excluded.brand, product_identity.brand),
                canonical_url = COALESCE(excluded.canonical_url, product_identity.canonical_url),
                image_url = COALESCE(excluded.image_url, product_identity.image_url),
                last_seen_price = COALESCE(excluded.last_seen_price, product_identity.last_seen_price),
                last_seen_at = excluded.last_seen_at,
                updated_at = excluded.updated_at
            """,
            (retailer, product_key, product_id, sku, upc, model, title, brand, canonical_url, image_url, last_seen_price, now if last_seen_price is not None else None, now, now),
        )
        await conn.commit()

    async def get_product_identity(self, retailer: str, product_key: str) -> dict[str, Any] | None:
        conn = self.require_conn()
        cursor = await conn.execute("SELECT * FROM product_identity WHERE retailer = ? AND product_key = ?", (retailer, product_key))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def record_alert_dedupe(self, *, guild_id: int, retailer: str, product_key: str, alert_key: str, current_price: float | None = None, channel_id: int | None = None, message_id: int | None = None, threshold_price: float | None = None, expires_at: str | None = None) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO alert_dedupe (guild_id, retailer, product_key, alert_key, channel_id, message_id, current_price, threshold_price, posted_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, retailer, product_key, alert_key) DO UPDATE SET
                channel_id = excluded.channel_id,
                message_id = excluded.message_id,
                current_price = excluded.current_price,
                threshold_price = excluded.threshold_price,
                posted_at = excluded.posted_at,
                expires_at = excluded.expires_at
            """,
            (guild_id, retailer, product_key, alert_key, channel_id, message_id, current_price, threshold_price, now, expires_at),
        )
        await conn.commit()

    async def find_recent_alert(
        self,
        *,
        guild_id: int,
        retailer: str,
        product_key: str,
        current_price: float | None = None,
        alert_key: str | None = None,
    ) -> dict[str, Any] | None:
        conn = self.require_conn()
        now = utc_now_iso()

        sql = """
            SELECT * FROM alert_dedupe
            WHERE guild_id = ? AND retailer = ? AND product_key = ? AND (expires_at IS NULL OR expires_at > ?)
        """
        params: list[Any] = [guild_id, retailer, product_key, now]

        if alert_key:
            sql += " AND alert_key = ?"
            params.append(alert_key)

        sql += " ORDER BY posted_at DESC LIMIT 1"

        cursor = await conn.execute(sql, tuple(params))
        row = await cursor.fetchone()
        if not row:
            return None

        data = dict(row)
        previous_price = data.get("current_price")
        data["same_or_higher_price"] = bool(current_price is not None and previous_price is not None and current_price >= float(previous_price))
        return data

    async def upsert_store_cache(self, *, retailer: str, zip_code: str, store_id: str, label: str | None = None, address: str | None = None, city: str | None = None, state: str | None = None, distance: float | None = None, url: str | None = None, source: str | None = None, expires_at: str | None = None) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute(
            """
            INSERT INTO store_cache (retailer, zip_code, store_id, label, address, city, state, distance, url, source, created_at, updated_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(retailer, zip_code, store_id) DO UPDATE SET
                label = COALESCE(excluded.label, store_cache.label),
                address = COALESCE(excluded.address, store_cache.address),
                city = COALESCE(excluded.city, store_cache.city),
                state = COALESCE(excluded.state, store_cache.state),
                distance = COALESCE(excluded.distance, store_cache.distance),
                url = COALESCE(excluded.url, store_cache.url),
                source = COALESCE(excluded.source, store_cache.source),
                updated_at = excluded.updated_at,
                expires_at = excluded.expires_at
            """,
            (retailer, zip_code, store_id, label, address, city, state, distance, url, source, now, now, expires_at),
        )
        await conn.commit()

    async def list_store_cache(self, *, retailer: str, zip_code: str, limit: int = 10) -> list[dict[str, Any]]:
        conn = self.require_conn()
        now = utc_now_iso()
        cursor = await conn.execute(
            """
            SELECT * FROM store_cache
            WHERE retailer = ? AND zip_code = ? AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY distance IS NULL, distance ASC, updated_at DESC
            LIMIT ?
            """,
            (retailer, zip_code, now, max(1, min(limit, 25))),
        )
        return [dict(row) for row in await cursor.fetchall()]

    async def start_scan_run(self, *, guild_id: int | None = None, user_id: int | None = None, retailer: str | None = None, query: str | None = None) -> str:
        conn = self.require_conn()
        scan_id = uuid4().hex
        await conn.execute(
            """
            INSERT INTO scan_runs (scan_id, guild_id, user_id, retailer, query, started_at, status)
            VALUES (?, ?, ?, ?, ?, ?, 'running')
            """,
            (scan_id, guild_id, user_id, retailer, query, utc_now_iso()),
        )
        await conn.commit()
        return scan_id

    async def finish_scan_run(self, scan_id: str, *, status: str = "finished", duration_ms: int | None = None, provider_calls: int = 0, cache_hits: int = 0, cache_misses: int = 0, results_found: int = 0, cards_posted: int = 0, errors: list[str] | None = None) -> None:
        conn = self.require_conn()
        await conn.execute(
            """
            UPDATE scan_runs
            SET finished_at = ?, duration_ms = ?, provider_calls = ?, cache_hits = ?, cache_misses = ?, results_found = ?, cards_posted = ?, errors_json = ?, status = ?
            WHERE scan_id = ?
            """,
            (utc_now_iso(), duration_ms, provider_calls, cache_hits, cache_misses, results_found, cards_posted, json.dumps(errors or []), status, scan_id),
        )
        await conn.commit()

    async def record_query_performance(self, *, guild_id: int, retailer: str, query: str, returned_products: int = 0, verified_hits: int = 0, review_hits: int = 0, blocked_hits: int = 0, avg_discount: float = 0.0) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        score = (verified_hits * 10) + (review_hits * 4) - (blocked_hits * 2) + min(returned_products, 20) + avg_discount
        await conn.execute(
            """
            INSERT INTO query_performance_memory (guild_id, retailer, query, scans, returned_products, verified_hits, review_hits, blocked_hits, avg_discount, score, last_success_at, created_at, updated_at)
            VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, retailer, query) DO UPDATE SET
                scans = query_performance_memory.scans + 1,
                returned_products = query_performance_memory.returned_products + excluded.returned_products,
                verified_hits = query_performance_memory.verified_hits + excluded.verified_hits,
                review_hits = query_performance_memory.review_hits + excluded.review_hits,
                blocked_hits = query_performance_memory.blocked_hits + excluded.blocked_hits,
                avg_discount = ((query_performance_memory.avg_discount * query_performance_memory.scans) + excluded.avg_discount) / (query_performance_memory.scans + 1),
                score = query_performance_memory.score + excluded.score,
                last_success_at = COALESCE(excluded.last_success_at, query_performance_memory.last_success_at),
                updated_at = excluded.updated_at
            """,
            (guild_id, retailer, query, returned_products, verified_hits, review_hits, blocked_hits, avg_discount, score, now if verified_hits or review_hits else None, now, now),
        )
        await conn.commit()

    async def prune_expired_cache(self) -> None:
        conn = self.require_conn()
        now = utc_now_iso()
        await conn.execute("DELETE FROM provider_response_cache WHERE expires_at <= ?", (now,))
        await conn.execute("DELETE FROM scan_result_cache WHERE expires_at <= ?", (now,))
        await conn.execute("DELETE FROM alert_dedupe WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
        await conn.execute("DELETE FROM store_cache WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
        await conn.commit()

    async def record_price_observation(
        self,
        *,
        retailer: str,
        product_key: str,
        current_price: float,
        product_id: str | None = None,
        sku: str | None = None,
        upc: str | None = None,
        store_id: str | None = None,
        zip_code: str | None = None,
        title: str | None = None,
        product_url: str | None = None,
        reference_price: float | None = None,
        reference_source: str | None = None,
        source_key: str | None = None,
    ) -> None:
        if not product_key or current_price <= 0:
            return
        conn = self.require_conn()
        await conn.execute(
            """
            INSERT INTO price_observations (
                observation_id, retailer, product_key, product_id, sku, upc,
                store_id, zip_code, title, product_url, current_price,
                reference_price, reference_source, source_key, observed_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uuid4().hex,
                retailer,
                product_key,
                product_id,
                sku,
                upc,
                store_id,
                zip_code,
                title,
                product_url,
                current_price,
                reference_price,
                reference_source,
                source_key,
                utc_now_iso(),
            ),
        )
        await conn.commit()

    async def upsert_product_identities_bulk(
        self,
        items: Iterable[Mapping[str, Any]],
        *,
        chunk_size: int = CATALOG_PERSIST_CHUNK_SIZE,
    ) -> BulkPersistResult:
        """Bulk form of :meth:`upsert_product_identity` for catalog batches.

        Accepts the same keyword fields as the single-row helper (as
        mappings), writes them as chunked multi-row upserts, and never
        commits — the caller commits once per batch. Rows are built and the
        connection is required before the first execute, so an exception from
        this method means nothing was written by it; chunk-level failures are
        isolated per row and reported in the result instead of raising.
        """

        indexed_rows: list[tuple[int, str, tuple[Any, ...]]] = []
        for index, item in enumerate(items):
            product_key = item.get("product_key")
            if not product_key:
                continue
            indexed_rows.append((index, str(product_key), _product_identity_row(item)))
        if not indexed_rows:
            return BulkPersistResult()
        conn = self.require_conn()
        return await self._bulk_insert_chunked(
            conn,
            indexed_rows,
            insert_sql=_product_identity_insert_sql,
            chunk_size=chunk_size,
        )

    async def record_price_observations_bulk(
        self,
        items: Iterable[Mapping[str, Any]],
        *,
        chunk_size: int = CATALOG_PERSIST_CHUNK_SIZE,
    ) -> BulkPersistResult:
        """Bulk form of :meth:`record_price_observation` for catalog batches.

        Same contract as :meth:`upsert_product_identities_bulk`: same fields,
        same guards, chunked multi-row inserts, no commit, per-row failure
        isolation reported in the result.
        """

        indexed_rows: list[tuple[int, str, tuple[Any, ...]]] = []
        for index, item in enumerate(items):
            product_key = item.get("product_key")
            current_price = item.get("current_price")
            if not product_key or current_price is None or current_price <= 0:
                continue
            indexed_rows.append((index, str(product_key), _price_observation_row(item)))
        if not indexed_rows:
            return BulkPersistResult()
        conn = self.require_conn()
        return await self._bulk_insert_chunked(
            conn,
            indexed_rows,
            insert_sql=_price_observation_insert_sql,
            chunk_size=chunk_size,
        )

    async def _bulk_insert_chunked(
        self,
        conn: Any,
        indexed_rows: list[tuple[int, str, tuple[Any, ...]]],
        *,
        insert_sql: Callable[[int], str],
        chunk_size: int,
    ) -> BulkPersistResult:
        """Execute multi-row inserts in chunks with a per-row fallback.

        If a chunk statement fails, only that chunk is retried row by row, so
        one bad row cannot fail or lose the rest of the batch — the same
        isolation the old per-candidate loop had. Statements are counted so
        callers can emit write telemetry in the exact queue's style.
        """

        written = 0
        statements = 0
        failures: list[BulkPersistFailure] = []
        size = max(1, int(chunk_size))
        for start in range(0, len(indexed_rows), size):
            chunk = indexed_rows[start : start + size]
            try:
                await conn.execute(
                    insert_sql(len(chunk)),
                    tuple(value for _, _, params in chunk for value in params),
                )
                statements += 1
                written += len(chunk)
                continue
            except Exception:
                pass
            for index, product_key, params in chunk:
                try:
                    await conn.execute(insert_sql(1), params)
                    statements += 1
                    written += 1
                except Exception as exc:
                    failures.append(
                        BulkPersistFailure(index=index, product_key=product_key, error=exc)
                    )
        return BulkPersistResult(rows=written, statements=statements, failures=tuple(failures))

    async def get_price_reference(
        self,
        *,
        retailer: str,
        product_key: str,
        store_id: str | None = None,
        current_price: float | None = None,
        min_observations: int = 3,
        limit: int = 120,
    ) -> dict[str, Any] | None:
        if not product_key:
            return None
        store_rows = await self._fetch_price_observations(retailer=retailer, product_key=product_key, store_id=store_id, limit=limit) if store_id else []
        rows = store_rows
        scope = "store"
        if len(rows) < min_observations:
            rows = await self._fetch_price_observations(retailer=retailer, product_key=product_key, store_id=None, limit=limit)
            scope = "all-stores"
        if len(rows) < min_observations:
            return {"ready": False, "observation_count": len(rows), "needed": min_observations, "scope": scope, "source": "SniperPlug learning mode"}

        prices = sorted(float(row["current_price"]) for row in rows if row["current_price"] is not None and float(row["current_price"]) > 0)
        if len(prices) < min_observations:
            return None
        high_price = round(max(prices), 2)
        low_price = round(min(prices), 2)
        median_price = round(_median(prices), 2)
        reference_price = high_price
        if current_price is not None and reference_price <= current_price * 1.05:
            return {
                "ready": False,
                "observation_count": len(prices),
                "needed": min_observations,
                "scope": scope,
                "highest_price": high_price,
                "median_price": median_price,
                "lowest_price": low_price,
                "source": "SniperPlug observed price history",
                "reason": "No higher trusted baseline yet.",
            }
        return {
            "ready": True,
            "reference_price": reference_price,
            "source": f"SniperPlug observed high baseline ({scope}, {len(prices)} samples)",
            "observation_count": len(prices),
            "highest_price": high_price,
            "median_price": median_price,
            "lowest_price": low_price,
            "scope": scope,
            "first_seen_at": rows[-1]["observed_at"],
            "last_seen_at": rows[0]["observed_at"],
        }

    async def _fetch_price_observations(self, *, retailer: str, product_key: str, store_id: str | None, limit: int) -> list[Any]:
        conn = self.require_conn()
        safe_limit = max(3, min(limit, 500))
        if store_id:
            cursor = await conn.execute(
                """
                SELECT current_price, observed_at FROM price_observations
                WHERE retailer = ? AND product_key = ? AND store_id = ?
                ORDER BY observed_at DESC
                LIMIT ?
                """,
                (retailer, product_key, store_id, safe_limit),
            )
        else:
            cursor = await conn.execute(
                """
                SELECT current_price, observed_at FROM price_observations
                WHERE retailer = ? AND product_key = ?
                ORDER BY observed_at DESC
                LIMIT ?
                """,
                (retailer, product_key, safe_limit),
            )
        return await cursor.fetchall()

    async def add_clearance_seed(
        self,
        guild_id: int,
        user_id: int,
        retailer: str,
        title: str,
        sku: str | None = None,
        upc: str | None = None,
        product_url: str | None = None,
        store_id: str | None = None,
        zip_code: str | None = None,
        observed_price: float | None = None,
        notes: str | None = None,
    ) -> str:
        conn = self.require_conn()
        now = utc_now_iso()
        seed_id = uuid4().hex
        await conn.execute(
            """
            INSERT INTO clearance_seeds (
                seed_id, guild_id, created_by, retailer, title, sku, upc,
                product_url, store_id, zip_code, observed_price, notes,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (seed_id, guild_id, user_id, retailer, title, sku, upc, product_url, store_id, zip_code, observed_price, notes, now, now),
        )
        await conn.commit()
        return seed_id

    async def list_clearance_seeds(self, guild_id: int, retailer: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        conn = self.require_conn()
        safe_limit = max(1, min(limit, 25))
        if retailer:
            cursor = await conn.execute("SELECT * FROM clearance_seeds WHERE guild_id = ? AND retailer = ? ORDER BY created_at DESC LIMIT ?", (guild_id, retailer, safe_limit))
        else:
            cursor = await conn.execute("SELECT * FROM clearance_seeds WHERE guild_id = ? ORDER BY created_at DESC LIMIT ?", (guild_id, safe_limit))
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def save_deal(self, guild_id: int, user_id: int, deal_id: str) -> None:
        await self._insert_user_deal_event("saved_deals", guild_id, user_id, deal_id)

    async def report_dead(self, guild_id: int, user_id: int, deal_id: str) -> None:
        await self._insert_user_deal_event("dead_reports", guild_id, user_id, deal_id)

    async def _insert_user_deal_event(self, table: str, guild_id: int, user_id: int, deal_id: str) -> None:
        if table not in {"saved_deals", "dead_reports"}:
            raise ValueError("Invalid table name.")

        conn = self.require_conn()
        await conn.execute(f"INSERT OR IGNORE INTO {table} (guild_id, user_id, deal_id, created_at) VALUES (?, ?, ?, ?)", (guild_id, user_id, deal_id, utc_now_iso()))
        await conn.commit()

    async def stats(self, guild_id: int) -> dict[str, Any]:
        conn = self.require_conn()

        settings_cursor = await conn.execute("SELECT deals_channel_id FROM guild_settings WHERE guild_id = ?", (guild_id,))
        settings = await settings_cursor.fetchone()

        deals_cursor = await conn.execute("SELECT COUNT(*) AS count FROM deals")
        deals_count = (await deals_cursor.fetchone())["count"]

        reports_cursor = await conn.execute("SELECT COUNT(*) AS count FROM dead_reports WHERE guild_id = ?", (guild_id,))
        reports_count = (await reports_cursor.fetchone())["count"]

        return {
            "deals_channel_id": settings["deals_channel_id"] if settings else None,
            "alert_routes": await self.get_all_alert_routes(guild_id),
            "deals_count": deals_count,
            "dead_reports_count": reports_count,
        }


def _split_sql_script(script: str) -> list[str]:
    return [statement.strip() for statement in script.split(";") if statement.strip()]


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    count = len(ordered)
    midpoint = count // 2
    if count % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / 2
