"""Offline routing and permission checks for the real hybrid giveaway command."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from cogs import giveaway as gw


def make_channel(guild, number, kind=discord.ChannelType.text):
    spec = discord.Thread if kind == discord.ChannelType.public_thread else discord.TextChannel
    channel = Mock(spec=spec, guild=guild, id=number, mention=f"<#{number}>", type=kind)
    channel.is_news = lambda: kind == discord.ChannelType.news
    channel.perms = {i: discord.Permissions.all() for i in (guild.me.id, 12)}
    channel.permissions_for = lambda member: channel.perms[member.id]
    channel.send = AsyncMock(return_value=SimpleNamespace(
        id=number + 100, jump_url=f"https://discord.com/channels/{guild.id}/{number}/{number + 100}"
    ))
    return channel


@pytest.fixture
def ctx(monkeypatch):
    guild = SimpleNamespace(id=10, me=Mock(spec=discord.Member, id=11))
    context = SimpleNamespace(
        guild=guild, me=guild.me, author=Mock(spec=discord.Member, id=12),
        channel=make_channel(guild, 20), target=make_channel(guild, 30),
        interaction=object(), send=AsyncMock(), defer=AsyncMock(),
    )
    monkeypatch.setattr(gw, 'async_get_guild_settings', AsyncMock(return_value={'language': 'en'}))
    monkeypatch.setattr(gw, 'async_is_module_enabled', AsyncMock(return_value=True))
    monkeypatch.setattr(gw, 'async_create_giveaway', AsyncMock())
    monkeypatch.setattr(gw.os.path, 'isfile', lambda path: False)

    def translate(settings, key, **kw):
        suffix = ' {channel} {url}'.format(**kw) if key == 'giveaway.created' else ''
        return f'translated:{key}{suffix}'

    monkeypatch.setattr(gw, 'tr', translate)
    context.calls = Mock()
    context.calls.attach_mock(context.defer, 'defer')
    context.calls.attach_mock(gw.async_get_guild_settings, 'settings')
    context.calls.attach_mock(gw.async_is_module_enabled, 'enabled')
    return context


def start(ctx, duration='10m', winners=1, **kwargs):
    cog = gw.Giveaway.__new__(gw.Giveaway)
    asyncio.run(gw.Giveaway.g_start.callback(cog, ctx, duration, winners, 'Prize', **kwargs))
    if ctx.interaction is None:
        ctx.defer.assert_not_awaited()
    else:
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        assert ctx.calls.mock_calls[0][0] == 'defer'


def assert_post(ctx, target):
    target.send.assert_awaited_once()
    payload = target.send.await_args.kwargs
    assert isinstance(payload['embed'], discord.Embed)
    assert isinstance(payload['view'], gw.DynamicJoinView)
    msg = target.send.return_value
    gw.async_create_giveaway.assert_awaited_once()
    record = gw.async_create_giveaway.await_args.kwargs
    assert record['channel_id'] == str(target.id)
    assert record['message_id'] == str(msg.id)
    ctx.send.assert_awaited_once_with(
        f'translated:giveaway.created {target.mention} {msg.jump_url}', ephemeral=True
    )
    return payload


def test_explicit_channel(ctx):
    ctx.target.perms[ctx.me.id].attach_files = False
    start(ctx, channel=ctx.target)
    ctx.channel.send.assert_not_awaited()
    assert 'file' not in assert_post(ctx, ctx.target)


@pytest.mark.parametrize('slash', [True, False], ids=['slash', 'prefix'])
def test_omitted_channel(ctx, slash):
    if not slash:
        ctx.interaction = None
    start(ctx)
    assert_post(ctx, ctx.channel)


def test_announcement_with_banner(ctx, monkeypatch):
    ctx.target = make_channel(ctx.guild, 31, discord.ChannelType.news)
    monkeypatch.setattr(gw.os.path, 'isfile', lambda path: path == gw.BANNER_PATH)
    banner = Mock()
    monkeypatch.setattr(discord, 'File', Mock(return_value=banner))
    start(ctx, channel=ctx.target)
    payload = assert_post(ctx, ctx.target)
    assert payload['file'] is banner
    assert payload['embed'].image.url == 'attachment://giveaway_banner.png'


def assert_rejected(ctx, key):
    ctx.channel.send.assert_not_awaited()
    ctx.target.send.assert_not_awaited()
    gw.async_create_giveaway.assert_not_awaited()
    ctx.send.assert_awaited_once_with(f'translated:giveaway.{key}', ephemeral=True)


def test_foreign_guild(ctx):
    ctx.target.guild = SimpleNamespace(id=99, me=ctx.me)
    start(ctx, channel=ctx.target)
    assert_rejected(ctx, 'channel_invalid')


@pytest.mark.parametrize('member,permission', [
    ('author', 'view_channel'), ('author', 'send_messages'),
    ('me', 'view_channel'), ('me', 'send_messages'),
    ('me', 'embed_links'), ('me', 'attach_files'),
])
def test_target_permissions(ctx, monkeypatch, member, permission):
    if permission == 'attach_files':
        monkeypatch.setattr(gw.os.path, 'isfile', lambda path: path == gw.BANNER_PATH)
        monkeypatch.setattr(discord, 'File', Mock())
    setattr(ctx.target.perms[getattr(ctx, member).id], permission, False)
    start(ctx, channel=ctx.target)
    assert_rejected(ctx, 'channel_forbidden' if member == 'author' else 'channel_bot_permissions')


@pytest.mark.parametrize('denied', [None, 'author', 'me'])
def test_default_thread_uses_thread_send_permission(ctx, denied):
    ctx.channel = make_channel(ctx.guild, 40, discord.ChannelType.public_thread)
    for member in ('author', 'me'):
        perms = ctx.channel.perms[getattr(ctx, member).id]
        perms.send_messages = denied is not None
        perms.send_messages_in_threads = member != denied
    start(ctx)
    if denied is None:
        assert_post(ctx, ctx.channel)
    else:
        assert_rejected(ctx, 'channel_forbidden' if denied == 'author' else 'channel_bot_permissions')


def test_public_send_failure(ctx):
    ctx.target.send.side_effect = discord.DiscordException('offline')
    start(ctx, channel=ctx.target)
    ctx.target.send.assert_awaited_once()
    ctx.channel.send.assert_not_awaited()
    gw.async_create_giveaway.assert_not_awaited()
    ctx.send.assert_awaited_once_with('translated:giveaway.channel_send_failed', ephemeral=True)


@pytest.mark.parametrize('enabled,options,key', [
    (False, {}, 'disabled'),
    (True, {'duration': 'bad'}, 'invalid_duration'),
    (True, {'winners': 0}, 'min_winners'),
])
def test_existing_guards(ctx, enabled, options, key):
    ctx.interaction = None
    gw.async_is_module_enabled.return_value = enabled
    start(ctx, **options)
    assert_rejected(ctx, key)
