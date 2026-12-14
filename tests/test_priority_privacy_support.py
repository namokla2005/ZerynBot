import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import remind


@pytest.mark.parametrize('command', ['remindme', 'reminders'])
@pytest.mark.parametrize('route', ['slash', 'prefix', 'blocked', 'direct'])
def test_private_reminder(monkeypatch, command, route):
    events = []

    async def defer(*, ephemeral):
        assert ephemeral and not events
        events.append('ack')

    async def enabled(*args):
        events.append('db')
        return True

    monkeypatch.setattr(remind, 'async_is_module_enabled', enabled)
    monkeypatch.setattr(remind, 'async_get_guild_settings', AsyncMock(return_value={'language': 'en'}))
    monkeypatch.setattr(remind, 'async_add_reminder', AsyncMock(return_value=42))
    rows = [dict(id=42, guild_id='999', reason='private-text', remind_at=123456)]
    monkeypatch.setattr(remind, 'async_get_user_reminders', AsyncMock(return_value=rows))
    author = NS(id=2, display_name='User', display_avatar=NS(url='https://example.org/a'), send=AsyncMock())
    if route == 'blocked':
        author.send.side_effect = discord.Forbidden(NS(status=403, reason='Forbidden'), 'blocked')
    interaction = NS(response=NS(is_done=lambda: 'ack' in events), is_expired=lambda: False) if route == 'slash' else None
    ctx = NS(author=author, guild=None if route == 'direct' else NS(id=1), interaction=interaction,
             command=NS(name=command), kwargs={'dm': True} if command == 'remindme' else {},
             defer=defer, send=AsyncMock())
    cog = object.__new__(remind.Remind)

    async def invoke():
        await cog.cog_before_invoke(ctx)
        if command == 'remindme':
            await cog.remindme.callback(cog, ctx, '10m', 'private-text', True)
            assert remind.async_add_reminder.await_args.kwargs['channel_id'] == ''
        else:
            await cog.reminders_list.callback(cog, ctx)

    asyncio.run(invoke())
    if route in ('prefix', 'blocked'):
        assert all('embed' not in call.kwargs and 'private-text' not in str(call) for call in ctx.send.await_args_list)
        author.send.assert_awaited_once()
        assert 'private-text' in author.send.await_args.kwargs['embed'].description
        if route == 'blocked':
            ctx.send.assert_awaited_once()
    else:
        ctx.send.assert_awaited_once()
        assert 'private-text' in ctx.send.await_args.kwargs['embed'].description
        if interaction:
            assert ctx.send.await_args.kwargs.get('ephemeral') is True
            assert events == ['ack', 'db']
