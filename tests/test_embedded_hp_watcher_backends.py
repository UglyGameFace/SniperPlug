from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from sniperplug import process_runtime
from sniperplug.process_runtime import ProcessIsolatedSniperPlugBot


REMOTE_ENV_NAMES = (
    "TURSO_DATABASE_URL",
    "TURSO_AUTH_TOKEN",
    "LIBSQL_URL",
    "LIBSQL_AUTH_TOKEN",
)
EMBED_ENV_NAMES = (
    "SNIPERPLUG_EMBED_HP_WATCHER",
    "SNIPERPLUG_EMBED_TARGET_WATCHER",
    "SNIPERPLUG_EMBED_READER",
    "SNIPERPLUG_LOCAL_SQLITE",
)


class _FakeDatabase:
    def __init__(self, backend: str) -> None:
        self.backend = backend


def _bare_bot(*, local_sqlite_mode: bool, backend: str) -> ProcessIsolatedSniperPlugBot:
    bot = object.__new__(ProcessIsolatedSniperPlugBot)
    bot._local_sqlite_mode = local_sqlite_mode
    bot.db = _FakeDatabase(backend)
    bot.settings = SimpleNamespace(database_path="./data/sniperplug.sqlite3")
    bot._embedded_watcher_tasks = {}
    bot._sqlite_backup_task = None
    return bot


async def _cancel_bot_tasks(bot: ProcessIsolatedSniperPlugBot) -> None:
    tasks = [
        task
        for task in (
            *bot._embedded_watcher_tasks.values(),
            bot._sqlite_backup_task,
        )
        if task is not None
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def hp_runner_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def _stub_hp_watcher(settings: Any) -> None:
        calls.append(settings)
        await asyncio.Event().wait()

    async def _stub_backup_loop(db: Any, **kwargs: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(process_runtime, "run_hp_watcher", _stub_hp_watcher)
    monkeypatch.setattr(
        process_runtime, "run_local_sqlite_backup_loop", _stub_backup_loop
    )
    return calls


def _base_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*REMOTE_ENV_NAMES, *EMBED_ENV_NAMES):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SNIPERPLUG_EMBED_TARGET_WATCHER", "false")
    monkeypatch.setenv("SNIPERPLUG_EMBED_READER", "false")


@pytest.mark.asyncio
async def test_embedded_hp_watcher_starts_under_turso_backend(
    monkeypatch: pytest.MonkeyPatch,
    hp_runner_calls: list[Any],
) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("SNIPERPLUG_EMBED_HP_WATCHER", "true")
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://example.invalid")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
    bot = _bare_bot(local_sqlite_mode=False, backend="turso-process-isolated")

    bot._start_local_sqlite_services()
    try:
        assert list(bot._embedded_watcher_tasks) == ["hp"]
        await asyncio.sleep(0.1)
        assert len(hp_runner_calls) == 1
        assert hp_runner_calls[0].require_remote_database is False
        assert hp_runner_calls[0].run_once is False
    finally:
        await _cancel_bot_tasks(bot)


@pytest.mark.asyncio
async def test_embedded_hp_watcher_starts_under_bridge_sqlite(
    monkeypatch: pytest.MonkeyPatch,
    hp_runner_calls: list[Any],
) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("SNIPERPLUG_EMBED_HP_WATCHER", "true")
    monkeypatch.setenv("SNIPERPLUG_LOCAL_SQLITE", "true")
    bot = _bare_bot(local_sqlite_mode=True, backend="sqlite")

    bot._start_local_sqlite_services()
    try:
        assert list(bot._embedded_watcher_tasks) == ["hp"]
        await asyncio.sleep(0.1)
        assert len(hp_runner_calls) == 1
    finally:
        await _cancel_bot_tasks(bot)


@pytest.mark.asyncio
async def test_embedded_hp_watcher_rejects_unknown_backend(
    monkeypatch: pytest.MonkeyPatch,
    hp_runner_calls: list[Any],
) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("SNIPERPLUG_EMBED_HP_WATCHER", "true")
    bot = _bare_bot(local_sqlite_mode=False, backend="unknown")

    with pytest.raises(RuntimeError, match="Embedded HP watcher requires"):
        bot._start_local_sqlite_services()
    assert hp_runner_calls == []


@pytest.mark.asyncio
async def test_embedded_target_watcher_still_requires_local_sqlite(
    monkeypatch: pytest.MonkeyPatch,
    hp_runner_calls: list[Any],
) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("SNIPERPLUG_EMBED_HP_WATCHER", "false")
    monkeypatch.setenv("SNIPERPLUG_EMBED_TARGET_WATCHER", "true")
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://example.invalid")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
    bot = _bare_bot(local_sqlite_mode=False, backend="turso-process-isolated")

    with pytest.raises(RuntimeError, match="SNIPERPLUG_LOCAL_SQLITE=true"):
        bot._start_local_sqlite_services()


@pytest.mark.asyncio
async def test_no_embedded_watchers_configured_under_turso_by_default(
    monkeypatch: pytest.MonkeyPatch,
    hp_runner_calls: list[Any],
) -> None:
    _base_env(monkeypatch)
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://example.invalid")
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "test-token")
    bot = _bare_bot(local_sqlite_mode=False, backend="turso-process-isolated")

    bot._start_local_sqlite_services()
    try:
        assert bot._embedded_watcher_tasks == {}
        assert hp_runner_calls == []
    finally:
        await _cancel_bot_tasks(bot)
