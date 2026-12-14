"""Offline regression coverage for atomic XP and durable giveaway completion."""
import asyncio
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import database


def test_message_cooldown_concurrent_and_boundary(temp_db, monkeypatch):
    from cogs import leveling as cog
    monkeypatch.setattr(cog, 'async_is_module_enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(cog, 'async_get_leveling_settings', AsyncMock(return_value={'message_xp_min': 20, 'message_xp_max': 20}))
    monkeypatch.setattr(cog.time, 'time', lambda: 1000.)
    obj = object.__new__(cog.Leveling)
    obj._handle_level_up = AsyncMock()
    msg = SimpleNamespace(author=SimpleNamespace(bot=False, id=2), guild=SimpleNamespace(id=1), channel=None)
    async def run():
        await asyncio.gather(*(obj.on_message(msg) for _ in range(12)))
        row = await database.async_get_user_level('1', '2')
        assert row['xp'] == 20
        monkeypatch.setattr(cog.time, 'time', lambda: 1059.)
        await obj.on_message(msg)
        assert (await database.async_get_user_level('1', '2'))['xp'] == 20
        monkeypatch.setattr(cog.time, 'time', lambda: 1060.)
        await obj.on_message(msg)
        assert (await database.async_get_user_level('1', '2'))['xp'] == 40
    asyncio.run(run())


@pytest.mark.parametrize('settings', [
    {'message_xp_min': -1}, {'message_xp_min': 30, 'message_xp_max': 2},
    {'message_xp_min': 'bad'}, {'message_xp_max': None},
    {'message_xp_min': 1.5}, {'message_xp_max': 2**63},
])
def test_invalid_message_xp_fails_closed(temp_db, monkeypatch, settings):
    from cogs import leveling as cog
    monkeypatch.setattr(cog, 'async_is_module_enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(cog, 'async_get_leveling_settings', AsyncMock(return_value=settings))
    obj = object.__new__(cog.Leveling)
    msg = SimpleNamespace(author=SimpleNamespace(bot=False, id=22), guild=SimpleNamespace(id=11), channel=None)
    asyncio.run(obj.on_message(msg))
    assert asyncio.run(database.async_get_user_level('11', '22'))['xp'] == 0


def test_migration_preserves_legacy_rows_and_is_idempotent(temp_db):
    with database.get_db_connection() as conn:
        for name in ('winners_json', 'delivery_token', 'delivery_lease_until', 'announced_at'):
            conn.execute(f'ALTER TABLE giveaways DROP COLUMN {name}')
        conn.execute("INSERT INTO giveaways(message_id, ended, prize, participants_json) VALUES ('old', 1, 'legacy', '[\"10\"]')")
        conn.commit()
    database.init_db()
    database.init_db()
    row = asyncio.run(database.async_get_giveaway('old'))
    assert row['prize'] == 'legacy'
    assert row['participants_json'] == '["10"]'
    assert row['winners_json'] is None
    from database.events import async_claim_giveaway_delivery, async_get_pending_giveaway_deliveries
    assert asyncio.run(async_claim_giveaway_delivery('old')) is None
    assert asyncio.run(async_get_pending_giveaway_deliveries()) == []


@pytest.mark.parametrize('gain', [-1, 'bad', None, 2**63, 1.5])
def test_invalid_voice_xp_configuration_skips_early(temp_db, monkeypatch, caplog, gain):
    from cogs import leveling as cog
    monkeypatch.setattr(cog, 'async_is_module_enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(cog, 'async_get_leveling_settings', AsyncMock(return_value={'voice_xp': gain}))
    guild = SimpleNamespace(id=1, voice_channels=[SimpleNamespace(members=[])], afk_channel=None)
    obj = object.__new__(cog.Leveling)
    obj.bot = SimpleNamespace(guilds=[guild])
    asyncio.run(obj.voice_xp_task.coro(obj))
    assert 'Invalid voice XP configuration' in caplog.text


def test_invalid_cooldown_arguments_fail_without_writes(temp_db):
    with pytest.raises(ValueError):
        asyncio.run(database.async_add_user_xp('1', '2', 20, level_from_xp=lambda xp: 0, message_cooldown=60))
    assert asyncio.run(database.async_get_user_level('1', '2'))['xp'] == 0


def test_message_claim_preserves_concurrent_voice_awards(temp_db):
    async def run():
        results = await asyncio.gather(*(
            database.async_add_user_xp('1', '2', 20, level_from_xp=lambda xp: xp // 100,
                last_message_at=1000, message_cooldown=60) for _ in range(12)
        ), *(database.async_add_user_xp('1', '2', 10, level_from_xp=lambda xp: xp // 100) for _ in range(12)))
        assert sum(r is not None for r in results) == 13
        assert (await database.async_get_user_level('1', '2'))['xp'] == 140
    asyncio.run(run())


def test_loop_and_manual_roll_concurrent_use_fresh_entries(temp_db, monkeypatch):
    from cogs import giveaway as cog
    monkeypatch.setattr(cog, 'async_get_guild_settings', AsyncMock(return_value={}))
    message = SimpleNamespace(edit=AsyncMock(), jump_url='https://example.invalid/3')
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message), send=AsyncMock())
    obj = object.__new__(cog.Giveaway)
    obj.bot = SimpleNamespace(get_channel=lambda _: channel)
    async def run():
        await database.async_create_giveaway('1', '2', '3', '4', 'prize', 10, int(time.time()) + 3600)
        stale = await database.async_get_giveaway('3')
        assert (await database.async_toggle_giveaway_participant('3', '10'))['joined']
        # Make the scheduled draw due after the valid entry.
        with sqlite3.connect(temp_db) as conn:
            conn.execute("UPDATE giveaways SET end_at = 1 WHERE message_id = '3'")
        stale['end_at'] = 1
        await asyncio.gather(obj.roll_giveaway(stale), obj.giveaway_loop.coro(obj))
        final = await database.async_get_giveaway('3')
        assert json.loads(final['winners_json']) == ['10']
        assert final['announced_at'] > 0
        assert channel.send.await_count == 1
    asyncio.run(run())


def test_roll_retry_does_not_reroll_or_duplicate_success(temp_db, monkeypatch):
    from cogs import giveaway as cog
    monkeypatch.setattr(cog, 'async_get_guild_settings', AsyncMock(return_value={}))
    message = SimpleNamespace(edit=AsyncMock(), jump_url='https://example.invalid/3')
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message), send=AsyncMock(side_effect=[RuntimeError('offline'), SimpleNamespace(id=9)]))
    obj = object.__new__(cog.Giveaway)
    obj.bot = SimpleNamespace(get_channel=lambda _: channel)
    async def run():
        await database.async_create_giveaway('1', '2', '3', '4', 'prize', 1, 10)
        await database.async_update_giveaway('3', participants_json='["10", "11"]')
        stale = await database.async_get_giveaway('3')
        await obj.roll_giveaway(stale)
        first = await database.async_get_giveaway('3')
        assert first['ended'] == 1
        assert first['winners_json'] is not None
        assert first['announced_at'] == 0
        await obj.giveaway_loop.coro(obj)
        final = await database.async_get_giveaway('3')
        assert final['winners_json'] == first['winners_json']
        assert final['announced_at'] > 0
        await obj.roll_giveaway(stale)
        assert channel.send.await_count == 2
    asyncio.run(run())


def test_giveaway_claim_is_exclusive_durable_and_retryable(temp_db):
    from database import events
    async def run():
        await database.async_create_giveaway('1', '2', '3', '4', 'prize', 1, 10)
        await database.async_update_giveaway('3', participants_json='["10", "11", "12"]')
        claims = await asyncio.gather(*(events.async_claim_giveaway_delivery('3', now=100) for _ in range(12)))
        claimed = [x for x in claims if x is not None]
        assert len(claimed) == 1
        first = claimed[0]
        assert len(json.loads(first['winners_json'])) == 1
        assert await database.async_toggle_giveaway_participant('3', '13') is None
        assert await events.async_claim_giveaway_delivery('3', now=101) is None
        retry = await events.async_claim_giveaway_delivery('3', now=1000)
        assert retry['winners_json'] == first['winners_json']
        assert not await events.async_finish_giveaway_delivery('3', first['delivery_token'])
        assert await events.async_finish_giveaway_delivery('3', retry['delivery_token'])
        assert await events.async_claim_giveaway_delivery('3', now=2000) is None
        assert await events.async_claim_giveaway_delivery('missing', now=2000) is None
    asyncio.run(run())
