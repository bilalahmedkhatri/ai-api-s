"""Opt-in provider key regression tests against isolated PostgreSQL."""

import asyncio
import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from app.models.db_models import ProviderAPIKey
from app.services import key_manager
from sqlalchemy import select, text
from sqlalchemy.sql.dml import Update

from tests import test_user_access_postgres

pg_sessions = test_user_access_postgres.pg_sessions
NOW = datetime.datetime(2026, 12, 27, tzinfo=datetime.UTC)
PROVIDER = "fixture-provider"
PREVIOUS = "ba20d619c2f1"
REVISION = "b761ca2b01ef"


@pytest.fixture
def key_clock(monkeypatch):
    ticks = [NOW]
    monkeypatch.setattr(key_manager, "_utc_now", lambda: ticks[0])
    monkeypatch.setattr(key_manager, "decrypt_token", lambda value: value)
    return ticks


async def seed(factory, label="primary", **fields):
    async with factory() as session:
        key = ProviderAPIKey(provider=PROVIDER, label=label, encrypted_key=label, **fields)
        session.add(key)
        await session.commit()
        return key.id


async def test_migration_preserves_legacy_rows_through_upgrade_and_downgrade(pg_sessions):
    def migrate(connection):
        config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
        config.attributes["connection"] = connection
        connection.execute(
            text(
                "CREATE TEMP TABLE provider_api_keys "
                "(id INTEGER PRIMARY KEY, encrypted_key TEXT, is_active BOOLEAN, "
                "requests_today INTEGER, total_count BIGINT) ON COMMIT DROP"
            )
        )
        connection.execute(
            text(
                "INSERT INTO provider_api_keys VALUES "
                "(7, 'fixture-ciphertext-a', false, 4, 9), (8, 'fixture-ciphertext-b', true, 2, 3)"
            )
        )
        command.stamp(config, PREVIOUS)
        command.upgrade(config, REVISION)
        rows = connection.execute(text("SELECT * FROM provider_api_keys ORDER BY id")).all()
        expected = [
            (7, "fixture-ciphertext-a", False, 4, 9),
            (8, "fixture-ciphertext-b", True, 2, 3),
        ]
        assert [row[:5] for row in rows] == expected
        assert all(
            isinstance(row.quota_day, datetime.date) and row.cooldown_until is None for row in rows
        )
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == REVISION
        )
        command.downgrade(config, PREVIOUS)
        assert (
            connection.execute(text("SELECT * FROM provider_api_keys ORDER BY id")).all()
            == expected
        )

    async with pg_sessions.begin() as session:
        connection = await session.connection()
        await connection.run_sync(migrate)


async def test_utc_rollover_racing_reservations_cannot_erase_usage(pg_sessions, key_clock):
    yesterday = NOW.date() - datetime.timedelta(days=1)
    key_id = await seed(
        pg_sessions, daily_limit=3, requests_today=3, total_count=9, quota_day=yesterday
    )
    disabled_id = await seed(
        pg_sessions, "disabled", is_active=False, requests_today=7, quota_day=yesterday
    )
    start = asyncio.Event()

    async def reserve():
        await start.wait()
        async with pg_sessions() as session:
            return await key_manager.get_next_available_key(session, PROVIDER, reserve=True)

    async def reset():
        await start.wait()
        async with pg_sessions() as session:
            return await key_manager.reset_daily_counts(session, PROVIDER)

    tasks = [asyncio.create_task(reserve()) for _ in range(12)]
    resets = [asyncio.create_task(reset()) for _ in range(2)]
    start.set()
    await asyncio.wait_for(asyncio.gather(*tasks, *resets), timeout=15)
    assert [task.result() for task in tasks if task.result() is not None] == [
        (key_id, "primary")
    ] * 3
    async with pg_sessions() as session:
        assert await key_manager.reset_daily_counts(session, PROVIDER) == 0
        key = await session.get(ProviderAPIKey, key_id)
        disabled = await session.get(ProviderAPIKey, disabled_id)
        assert (key.quota_day, key.requests_today, key.total_count) == (NOW.date(), 3, 9)
        assert (disabled.is_active, disabled.requests_today) == (False, 0)


@pytest.mark.parametrize("change", ["cooldown", "disabled"])
async def test_reservation_rechecks_state_after_waiting_on_row_lock(pg_sessions, key_clock, change):
    key_id = await seed(pg_sessions, daily_limit=2, quota_day=NOW.date())
    await seed(pg_sessions, "fallback", priority=2, quota_day=NOW.date())

    async with pg_sessions() as writer, pg_sessions() as contender:
        key = await writer.get(ProviderAPIKey, key_id, with_for_update=True)
        if change == "disabled":
            key.is_active = False
        else:
            key.cooldown_until = NOW + datetime.timedelta(seconds=90)
        await writer.flush()
        contender_pid = await contender.scalar(text("SELECT pg_backend_pid()"))
        reached_update = asyncio.Event()
        execute = contender.execute

        async def observe(statement, *args, **kwargs):
            if isinstance(statement, Update):
                reached_update.set()
            return await execute(statement, *args, **kwargs)

        contender.execute = observe
        task = asyncio.create_task(
            key_manager.get_next_available_key(contender, PROVIDER, reserve=True)
        )
        try:
            await asyncio.wait_for(reached_update.wait(), timeout=5)
            async with asyncio.timeout(5):
                while not await writer.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"),
                    {"pid": contender_pid},
                ):
                    await asyncio.sleep(0.01)
            await writer.commit()
            assert (await asyncio.wait_for(task, timeout=5))[1] == "fallback"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async with pg_sessions() as session:
        key = await session.get(ProviderAPIKey, key_id)
        assert key.requests_today == 0
        if change == "cooldown":
            key_clock[0] += datetime.timedelta(seconds=90)
            assert await key_manager.get_next_available_key(session, PROVIDER, reserve=True) == (
                key_id,
                "primary",
            )


async def test_claim_skips_a_locked_key_and_keeps_daily_quota_atomic(pg_sessions, key_clock):
    locked_id = await seed(pg_sessions, daily_limit=1, quota_day=NOW.date())
    await seed(pg_sessions, "second", daily_limit=1, quota_day=NOW.date())
    await seed(pg_sessions, "third", daily_limit=1, quota_day=NOW.date())

    async with pg_sessions() as holder:
        await holder.get(ProviderAPIKey, locked_id, with_for_update=True)

        async def claim():
            async with pg_sessions() as session:
                return await key_manager.claim_provider_keys(session, PROVIDER)

        claims = await asyncio.wait_for(asyncio.gather(*(claim() for _ in range(6))), timeout=10)
        assert sorted(key for claim_batch in claims for key in claim_batch) == ["second", "third"]
        await holder.commit()

    async with pg_sessions() as session:
        assert await key_manager.claim_provider_keys(session, PROVIDER) == ["primary"]
        assert await key_manager.claim_provider_keys(session, PROVIDER) == []
        counts = (
            await session.execute(select(ProviderAPIKey.requests_today, ProviderAPIKey.total_count))
        ).all()
        assert counts == [(1, 1)] * 3
