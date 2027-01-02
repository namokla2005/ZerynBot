"""Offline regression tests for permission recovery and audit attribution."""
import asyncio
import json
from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs import automod as am, verify as vf


@pytest.fixture
def env(monkeypatch):
    role = NS(id=90, mention='<@&90>')
    ch = Mock(spec=discord.TextChannel, id=7, name='gate', mention='#gate')
    ch.overwrites_for.return_value = discord.PermissionOverwrite(attach_files=False, add_reactions=True)
    bad = NS(id=8, name='bad', overwrites_for=lambda _: discord.PermissionOverwrite(),
             set_permissions=AsyncMock(side_effect=RuntimeError('denied')))
    guild = NS(id=1, name='G', owner_id=99, default_role=role, ban=AsyncMock(),
               channels=[ch, bad], text_channels=[ch, bad], get_role=lambda _: role,
               get_channel=lambda i: ch if i == 7 else bad, get_member=lambda i: actor(i))
    ctx = NS(guild=guild, send=AsyncMock(), user=actor(3),
             author=NS(display_name='tester', display_avatar=NS(url='https://example.org/avatar')))
    settings = dict(channel_id='7', pending_role_id='90', anti_nuke_enabled=1,
                    nuke_actions=['channel_delete'], nuke_threshold=5)
    update = AsyncMock()
    for mod, key in [(am, 'automod'), (vf, 'verify')]:
        monkeypatch.setattr(mod, 'async_get_guild_settings', AsyncMock(return_value={}))
        monkeypatch.setattr(mod, f'async_get_{key}_settings', AsyncMock(return_value=settings))
    monkeypatch.setattr(am, 'async_is_module_enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(am, 'async_update_automod_settings', update)
    monkeypatch.setattr(vf, 'async_upsert_verify_settings', update)
    cog = am.Automod.__new__(am.Automod)
    cog.bot, cog.nuke_cache, cog.nuke_last_handled = NS(), defaultdict(list), {}
    cog.raid_locked_guilds, cog._log_automod = set(), AsyncMock()
    return NS(ctx=ctx, guild=guild, ch=ch, bad=bad, settings=settings, update=update,
              am=cog, vf=vf.Verify.__new__(vf.Verify))


def actor(uid):
    return NS(id=uid, bot=False, mention=f'<@{uid}>', roles=[], guild_permissions=discord.Permissions.none())


@pytest.mark.parametrize('gate', [True, False])
def test_partial_apply_restore_and_repeat(env, gate):
    e = env
    original = e.ch.overwrites_for.return_value.pair()
    def apply():
        if gate:
            asyncio.run(e.vf.verify_enable.callback(e.vf, e.ctx))
        else:
            asyncio.run(e.am._trigger_raid_lockdown(e.guild, e.settings, 7))
    apply()
    e.settings.update(e.update.await_args.kwargs)
    saved = json.loads(e.settings['saved_overrides' if gate else 'raid_snapshot'])
    assert [row['channel_id'] for row in saved] == ['7']
    changed = e.ch.set_permissions.await_args.kwargs['overwrite']
    assert changed.attach_files is False and changed.add_reactions is True
    assert (changed.view_channel is True if gate else changed.send_messages is False)
    calls_before_repeat = e.update.await_count
    apply()
    # Snapshot được ghi theo từng kênh ngay sau khi đổi quyền nên lần apply đầu có thể
    # gọi update nhiều lần; lần apply thứ hai (đã có snapshot) không được gọi thêm.
    if not gate:
        assert calls_before_repeat == 1
    assert e.update.await_count == calls_before_repeat
    e.ch.set_permissions.assert_awaited_once()
    if gate:
        assert asyncio.run(e.vf._restore_gate(e.ctx)) == (1, 0)
    else:
        assert asyncio.run(e.am._unlock_guild(e.guild, e.settings)) == (1, 0)
    assert e.ch.set_permissions.await_args.kwargs['overwrite'].pair() == original


@pytest.mark.parametrize('mode', ['failed', 'empty', 'prior'])
def test_no_false_status(env, mode):
    e = env
    if mode == 'prior':
        e.settings.update(saved_overrides='[{"channel_id":"7"}]', raid_snapshot='[{"channel_id":"7"}]')
    else:
        e.guild.channels = e.guild.text_channels = [e.bad] if mode == 'failed' else []
    asyncio.run(e.vf.verify_enable.callback(e.vf, e.ctx))
    asyncio.run(e.am.raidlock.callback(e.am, e.ctx))
    asyncio.run(e.am._trigger_raid_lockdown(e.guild, e.settings, 7))
    # Không được ghi trạng thái "đã bật/đã khoá" khi không có kênh nào đổi được.
    # (Nhánh verify có thể ghi rồi xoá snapshot gốc → saved_overrides="[]".)
    assert not e.am.raid_locked_guilds
    for call in e.update.await_args_list:
        assert call.kwargs.get("enabled") != 1
        assert "raid_locked" not in call.kwargs
    if mode == 'prior':
        assert e.update.await_count == 0
    else:
        assert any(c.kwargs.get("saved_overrides") == "[]" for c in e.update.await_args_list)


def test_verify_log_color(env):
    asyncio.run(vf._log_verify(env.ctx, {'log_channel_id': '7'}, [], []))
    assert env.ch.send.await_args.kwargs['embed'].color == discord.Color.green()


def entry(i, uid, kind='channel_delete'):
    return NS(id=100+i, target=NS(id=i), action=discord.AuditLogAction[kind],
              user=actor(uid), created_at=discord.utils.utcnow())


@pytest.mark.parametrize('case', ['empty', 'role', 'split', 'stale', 'wrong', 'missing',
                                  'duplicate', 'mixed', 'immune', 'delay', 'valid'])
def test_attribution(env, monkeypatch, case):
    e = env
    if case == 'empty':
        e.settings['nuke_actions'] = []
    if case == 'mixed':
        e.settings['nuke_actions'].append('role_delete')
    if case == 'immune':
        e.settings['immune_roles'] = ['77']
        e.guild.get_member = lambda i: NS(**{**vars(actor(i)), 'roles': [NS(id=77)]})
    monkeypatch.setattr(am.asyncio, 'sleep', AsyncMock())
    calls = []
    async def logs(limit, action):
        calls.append(action)
        if case == 'missing' or (case == 'delay' and len(calls) == 1):
            return
        for i in range(5):
            row = entry(i, 4 if case == 'split' and i == 4 else 3, action.name)
            if case == 'stale':
                row.created_at -= timedelta(seconds=11)
            if case == 'wrong':
                row.target.id += 20
            if case == 'duplicate':
                row.id = 100
            yield row
    e.guild.audit_logs = logs
    for i in range(5):
        kind = 'role_delete' if case == 'role' or (case == 'mixed' and i == 4) else 'channel_delete'
        asyncio.run(e.am._on_delete_event(e.guild, kind, str(i)))
    if case in ('empty', 'role'):
        assert not calls and not e.am.nuke_cache['1']
    if case in ('valid', 'delay'):
        e.guild.ban.assert_awaited_once()
        assert e.guild.ban.await_args.args[0].id == 3
    else:
        e.guild.ban.assert_not_awaited()


def test_guild_update_audit(env):
    env.settings.update(nuke_actions=['guild_update'], nuke_threshold=2)
    for i in [1, 1, 2]:
        row = entry(i, 3, 'guild_update')
        row.guild = row.target = env.guild
        asyncio.run(env.am.on_audit_log_entry_create(row))
    env.guild.ban.assert_awaited_once()


def test_concurrent_lockdown_has_one_snapshot_and_one_write(env):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def apply(*args, **kwargs):
            entered.set()
            await release.wait()
        env.guild.text_channels = [env.ch]
        env.ch.set_permissions.side_effect = apply
        first = asyncio.create_task(env.am._start_lockdown(env.guild, env.settings))
        await entered.wait()
        competing = await asyncio.gather(*(env.am._start_lockdown(env.guild, env.settings) for _ in range(99)))
        assert competing == [False] * 99
        release.set()
        assert await first is True
    asyncio.run(run())
    env.ch.set_permissions.assert_awaited_once()
    env.update.assert_awaited_once()


def test_audit_retry_yields_to_other_tasks(env):
    ticks = []
    async def empty_logs(**kwargs):
        if False:
            yield None
    env.guild.audit_logs = empty_logs
    async def run():
        async def heartbeat():
            for i in range(3):
                await asyncio.sleep(0.01)
                ticks.append(i)
        async def lookup():
            await env.am._find_delete_entry(env.guild, discord.AuditLogAction.channel_delete, '7')
            assert ticks == [0, 1, 2]
        await asyncio.gather(lookup(), heartbeat())
    asyncio.run(run())
    assert ticks == [0, 1, 2]
