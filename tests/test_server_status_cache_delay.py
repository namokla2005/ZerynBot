"""Real discord.py cache/reorder regressions; HTTP fake never dispatches gateway."""
import asyncio
from types import SimpleNamespace

import discord
import pytest

from test_server_status_review import rig  # Reuse isolated SQLite/network guards.


def fresh_category(rig, position):
    rig.guild._channels.pop(20)
    rig.guild._channels.pop(21)
    rig.disown('category_id')
    rig.disown('metrics.voice.channel_id')
    rig.config['category_id'] = None
    rig.config['metrics']['voice']['channel_id'] = None
    rig.config['position'] = position
    rig.save()
    rig.add(30, 4, 'First', position=0)
    rig.add(40, 4, 'Last', position=7)


@pytest.mark.parametrize('position', ['top', 'bottom'])
def test_initial_category_and_voice_use_real_sdk_without_gateway(rig, position):
    fresh_category(rig, position)
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert [kind for kind, _ in rig.http.creates] == [4, 2]
    category_id = int(rig.stored()['category_id'])
    voice_id = int(rig.stored()['metrics']['voice']['channel_id'])
    category = rig.guild.get_channel(category_id)
    voice = rig.guild.get_channel(voice_id)
    # discord.py itself inserts both REST results before returning to the worker.
    assert isinstance(category, discord.CategoryChannel)
    assert isinstance(voice, discord.VoiceChannel)
    assert voice.category is category
    assert rig.http.creates[1][1]['parent_id'] == category_id
    assert len(rig.http.moves) == 1
    rows = rig.http.moves[0]
    assert [row['id'] for row in rows] == (
        [category_id, 30, 40] if position == 'top' else [30, 40, category_id])
    assert [row['position'] for row in rows] == [0, 1, 2]
    assert all('parent_id' not in row for row in rows)
    # Apply the acknowledged remote ordering only now, like delayed gateway events.
    for row in rows:
        rig.guild.get_channel(row['id']).position = row['position']
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.moves) == 1
    assert len(rig.http.creates) == 2
    assert rig.http.edits == rig.http.deletes == []


@pytest.mark.parametrize('position', ['top', 'bottom'])
def test_fetch_resolved_category_can_move_even_when_absent_from_cache(rig, position):
    category = rig.guild._channels.pop(20)
    category.position = 1
    rig.add(30, 4, 'Other', position=0 if position == 'top' else 2)
    rig.config['position'] = position
    rig.save()
    fetched = []

    async def get_channel(cid):
        assert cid == 20
        fetched.append(cid)
        return {'id': '20', 'guild_id': '1', 'type': 4, 'name': category.name,
                'position': category.position, 'parent_id': None,
                'permission_overwrites': []}

    rig.http.get_channel = get_channel
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert fetched == [20]
    assert rig.guild.get_channel(20) is None
    assert len(rig.http.moves) == 1
    assert [row['id'] for row in rig.http.moves[0]] == (
        [20, 30] if position == 'top' else [30, 20])
    assert rig.http.creates == rig.http.deletes == []


@pytest.mark.parametrize('failure', ['timeout', 'cancel', 'forbidden'])
def test_failed_initial_move_keeps_bound_category_and_retries_without_duplicate(rig, monkeypatch, failure):
    fresh_category(rig, 'bottom')
    original = rig.http.bulk_channel_update

    async def fail_move(gid, rows, **kwargs):
        # Category create and durable binding precede the reorder request.
        assert rig.stored()['category_id'] == '101'
        assert ('category_id', 'bound', '101') in rig.resources()
        assert [kind for kind, _ in rig.http.creates] == [4]
        if failure == 'cancel':
            raise asyncio.CancelledError()
        if failure == 'timeout':
            raise TimeoutError('Reorder response lost')
        raise discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'),
                                {'code': 50013, 'message': 'Missing Permissions'})

    monkeypatch.setattr(rig.http, 'bulk_channel_update', fail_move)
    expected = {'cancel': asyncio.CancelledError, 'timeout': TimeoutError,
                'forbidden': discord.Forbidden}[failure]
    with pytest.raises(expected):
        asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.stored()['metrics']['voice']['channel_id'] is None
    assert rig.guild.get_channel(101) is not None
    monkeypatch.setattr(rig.http, 'bulk_channel_update', original)
    asyncio.run(rig.worker.ServerStatus.__new__(rig.worker.ServerStatus).reconcile_guild(rig.guild))
    assert [kind for kind, _ in rig.http.creates] == [4, 2]
    assert rig.stored()['category_id'] == '101'
    assert rig.stored()['metrics']['voice']['channel_id'] == '102'
    assert [row['id'] for row in rig.http.moves[0]] == [30, 40, 101]
    assert rig.http.deletes == []
