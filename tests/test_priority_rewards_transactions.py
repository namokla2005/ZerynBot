import asyncio
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

import database as db
from database.conn import _connect_async
from cogs import birthday, economy


@pytest.mark.parametrize('cache_miss', [False, True])
async def test_birthday_retry_after_restart(temp_db, monkeypatch, cache_miss):
    channel = NS(send=AsyncMock(side_effect=[None, RuntimeError('offline'), None]))
    role = 1
    members = {i: NS(id=i, mention=f'<@{i}>', display_avatar=NS(url='https://example.invalid/a'),
                     roles=[role], add_roles=AsyncMock()) for i in (22, 23)}
    guild = NS(id=901, name='test', get_channel=lambda _: channel, get_member=members.get,
               get_role=lambda _: role, me=NS(top_role=2))
    monkeypatch.setattr(birthday, 'async_get_birthdays_today', AsyncMock(return_value=[{'user_id': str(i)} for i in members]))
    monkeypatch.setattr(birthday, 'async_is_module_enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(birthday, 'async_get_guild_settings', AsyncMock(return_value={'language': 'en'}))
    monkeypatch.setattr(birthday, 'async_get_birthday_settings', AsyncMock(return_value={'channel_id': '7', 'role_id': '1'}))
    store = AsyncMock()
    monkeypatch.setattr(birthday, 'async_add_temp_role', store)
    for attempt in range(3 if cache_miss else 2):
        guild.get_member = {22: members[22]}.get if cache_miss and attempt == 1 else members.get
        cog = object.__new__(birthday.Birthday)
        cog.bot = NS(guilds=[guild])
        await birthday.Birthday.birthday_loop.coro(cog)
        db.init_db()
    for i, member in members.items():
        assert (await db.async_get_economy_user('901', str(i)))['wallet'] == 550
        assert (await db.async_get_user_level('901', str(i)))['xp'] == 200
        member.add_roles.assert_not_awaited()
    store.assert_not_awaited()
    embeds = [call.kwargs['embed'] for call in channel.send.await_args_list]
    assert len(embeds) == 3 and embeds[1].description == embeds[2].description != embeds[0].description
    assert '+500 Coins' in embeds[-1].fields[0].value


async def test_concurrent_birthday_claims(temp_db):
    async def claim(day):
        return await db.async_claim_birthday_reward('902', '22', day, 80, 120, level_from_xp=birthday._level_from_xp)
    await db.async_get_user_level('902', '22')
    await asyncio.gather(*(claim('2026-01-01') for _ in range(6)))
    assert (await db.async_get_economy_user('902', '22'))['wallet'] == 130
    assert (await db.async_get_user_level('902', '22'))['xp'] == 120
    await claim('2027-01-01')
    assert (await db.async_get_user_level('902', '22'))['xp'] == 240


async def test_blackjack_interrupted_during_deal(temp_db, monkeypatch):
    def interrupt(*args, **kwargs):
        raise asyncio.CancelledError
    monkeypatch.setattr(economy, 'BlackjackView', interrupt)
    ctx = NS(guild=NS(id=903), author=NS(id=22))
    with pytest.raises(asyncio.CancelledError):
        await economy.Economy.blackjack.callback(None, ctx, 40)
    assert (await db.async_get_economy_user('903', '22'))['wallet'] == 50


async def test_blackjack_recovery_and_insufficient_funds(temp_db):
    async def start():
        return await db.async_start_blackjack_game('904', '22', 40, ['A'], ['K'], ['2'])
    games = await asyncio.gather(start(), start())
    assert games.count(None) == 1
    game = next(i for i in games if i is not None)
    assert (await db.async_get_blackjack_game(game))['deck'] == ['2']
    assert (await db.async_get_economy_user('904', '22'))['wallet'] == 10
    db.init_db()
    assert sum(await asyncio.gather(*(db.async_refund_stale_blackjack_games() for _ in range(3)))) == 1
    assert not await db.async_settle_blackjack_game(game, '904', '22', 80, 'win', 'late')
    assert (await db.async_get_economy_user('904', '22'))['wallet'] == 50
    tx = await db.async_get_user_transactions('904', '22')
    assert sorted((t['kind'], t['amount']) for t in tx) == [('bet', -40), ('refund', 40)]


async def test_blackjack_failed_insert_rolls_back(temp_db):
    async with _connect_async() as conn:
        await conn.execute("CREATE TRIGGER fail BEFORE INSERT ON blackjack_games BEGIN SELECT RAISE(ABORT, 'failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        await db.async_start_blackjack_game('905', '22', 40, [], [], [])
    assert (await db.async_get_economy_user('905', '22'))['wallet'] == 50
    assert await db.async_get_user_transactions('905', '22') == []
