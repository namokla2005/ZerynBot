"""Periodic, non-destructive Discord server status reconciliation."""
import copy
import json
import logging

import discord
from discord.ext import commands, tasks

logger = logging.getLogger('BotV2.ServerStatus')


def _safe_overwrites(guild, channel=None):
    overwrites = {target: copy.deepcopy(value) for target, value in channel.overwrites.items()} if channel else {}
    for overwrite in overwrites.values():
        overwrite.connect = False
    overwrites.setdefault(guild.default_role, discord.PermissionOverwrite()).connect = False
    return overwrites

from database import async_get_guild_settings


def _counts(guild, managed_ids):
    channels = [channel for channel in guild.channels if channel.id not in managed_ids]
    complete = bool(guild.chunked)
    return {
        'members': sum(not member.bot for member in guild.members) if complete else None,
        'bots': sum(member.bot for member in guild.members) if complete else None,
        'channels': len(channels),
        'categories': sum(channel.type == discord.ChannelType.category for channel in channels),
        'voice': sum(channel.type == discord.ChannelType.voice for channel in channels),
    }


async def _read_settings(guild_id):
    from cache import cache
    await cache.adelete(f'settings:{guild_id}')
    return await async_get_guild_settings(guild_id)


async def _persist_id(guild_id, path, expected, value, token=None):
    # JSON path is allowlisted; json_set changes only the worker-owned ID.
    from database.conn import _connect_async
    from cache import cache
    allowed = {('category_id',)} | {('metrics', key, 'channel_id') for key in
        ('members', 'bots', 'channels', 'categories', 'voice')}
    if path not in allowed:
        raise ValueError('Unsupported server status ID path')
    json_path = '$.' + '.'.join(path)
    enabled_path = '$.metrics.' + path[1] + '.enabled' if len(path) == 3 else None
    async with _connect_async() as db:
        await _ledger(db)
        await db.execute('BEGIN IMMEDIATE')
        if token is not None:
            cursor = await db.execute(
                "SELECT 1 FROM server_status_resources WHERE guild_id=? AND slot=? "
                "AND token=? AND state='created' AND channel_id=?",
                (guild_id, '.'.join(path), token, value))
            if await cursor.fetchone() is None:
                raise RuntimeError('Server status resource intent lost before binding')
        cursor = await db.execute(
            'UPDATE guilds SET server_status_config = json_set(server_status_config, ?, ?) '
            'WHERE guild_id = ? AND server_status_enabled = 1 '
            'AND json_valid(server_status_config) '
            'AND json_extract(server_status_config, ?) IS ? '
            'AND (? IS NULL OR json_extract(server_status_config, ?) = 1)',
            (json_path, value, guild_id, json_path, expected, enabled_path, enabled_path))
        changed = cursor.rowcount == 1
        if changed and token is not None:
            cursor = await db.execute(
                "UPDATE server_status_resources SET state='bound' "
                "WHERE guild_id=? AND slot=? AND token=? AND state='created' AND channel_id=?",
                (guild_id, '.'.join(path), token, value))
            if cursor.rowcount != 1:
                raise RuntimeError('Server status resource intent lost during binding')
        await db.commit()
    if changed:
        await cache.adelete(f'settings:{guild_id}')
    return changed


REASON = 'server-status:reconcile'


async def _ledger(db):
    # Separate from dashboard JSON. Never expire uncertain attempts automatically.
    await db.execute('CREATE TABLE IF NOT EXISTS server_status_resources ('
                     'guild_id TEXT, slot TEXT, token TEXT NOT NULL, '
                     'state TEXT NOT NULL, channel_id TEXT, PRIMARY KEY (guild_id, slot))')


async def _owned(guild_id, path, channel_id):
    from database.conn import _connect_async
    async with _connect_async() as db:
        await _ledger(db)
        cursor = await db.execute(
            'SELECT 1 FROM server_status_resources WHERE guild_id=? AND slot=? '
            'AND state=\'bound\' AND channel_id=?',
            (guild_id, '.'.join(path), channel_id))
        return await cursor.fetchone() is not None


async def _claim(guild_id, path, expected):
    import uuid
    from database.conn import _connect_async
    token = uuid.uuid4().hex
    async with _connect_async() as db:
        await _ledger(db)
        await db.execute('BEGIN IMMEDIATE')
        cursor = await db.execute(
            'SELECT server_status_enabled, server_status_config FROM guilds WHERE guild_id=?',
            (guild_id,))
        row = await cursor.fetchone()
        if not row or not row[0]:
            return None
        config = json.loads(row[1])
        target = config
        for key in path[:-1]:
            target = target.get(key, {})
        if target.get(path[-1]) != expected or (len(path) == 3 and target.get('enabled') is not True):
            return None
        cursor = await db.execute(
            'SELECT state, channel_id FROM server_status_resources WHERE guild_id=? AND slot=?',
            (guild_id, '.'.join(path)))
        old = await cursor.fetchone()
        if old is not None and (old[0] not in ('bound', 'rejected') or old[1] != expected):
            logger.warning('Server status blocked by unresolved intent: %s %s; uncertain outcomes cannot be recovered automatically; administrator manual action required', guild_id, path)
            return None
        if old is None and expected is not None:
            logger.warning('Server status refuses unowned ID: %s %s', guild_id, expected)
            return None
        await db.execute(
            'INSERT OR REPLACE INTO server_status_resources VALUES (?, ?, ?, \'pending\', NULL)',
            (guild_id, '.'.join(path), token))
        await db.commit()
    return token


async def _record(guild_id, path, token, channel_id, state):
    from database.conn import _connect_async
    async with _connect_async() as db:
        cursor = await db.execute(
            'UPDATE server_status_resources SET channel_id=?, state=? '
            'WHERE guild_id=? AND slot=? AND token=?',
            (channel_id, state, guild_id, '.'.join(path), token))
        await db.commit()
        if cursor.rowcount != 1:
            raise RuntimeError('Server status resource intent lost')


async def _resolve(guild, path, channel_id, kind):
    if channel_id is None:
        return None
    if not await _owned(str(guild.id), path, channel_id):
        # A rejected replacement retains the previously verified missing ID.
        # It permits another create attempt, never edits to that old channel.
        from database.conn import _connect_async
        async with _connect_async() as db:
            cursor = await db.execute(
                "SELECT 1 FROM server_status_resources WHERE guild_id=? AND slot=? "
                "AND state='rejected' AND channel_id=?",
                (str(guild.id), '.'.join(path), channel_id))
            if await cursor.fetchone() is not None:
                return None
        logger.warning('Server status refuses unowned or unresolved channel %s; uncertain outcomes cannot be recovered automatically; administrator manual action required', channel_id)
        raise RuntimeError('Server status refuses channel without worker ownership')
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        # Cache absence is not proof of deletion. Only an authoritative 404 permits replacement.
        try:
            channel = await guild.fetch_channel(int(channel_id))
        except discord.NotFound:
            return None
    if channel.type != kind:
        raise RuntimeError('Server status owned channel has unexpected type')
    return channel


class _SingleCreateSession:
    """Guard the SDK session boundary without modifying the shared client."""

    def __init__(self, session, guild_id):
        self.session = session
        self.url = discord.http.Route('POST', '/guilds/{guild_id}/channels', guild_id=guild_id).url
        self.sent = False

    def request(self, method, url, **kwargs):
        if method != 'POST' or url != self.url:
            raise RuntimeError('Unexpected server status create route')
        if self.sent:
            raise RuntimeError('Server status create outcome uncertain; SDK retry blocked')
        self.sent = True
        # A redirect must not replay a non-idempotent POST either.
        kwargs['allow_redirects'] = False
        return self.session.request(method, url, **kwargs)


def _create_target(guild):
    # This private SDK integration is verified against 2.7.1. Fail closed on
    # upgrades rather than silently losing the single-request guarantee.
    if discord.__version__ != '2.7.1':
        raise RuntimeError('Server status create transport requires discord.py 2.7.1')
    http = guild._state.http
    if type(http) is not discord.http.HTTPClient:
        raise RuntimeError('Unsupported server status HTTP transport')
    scoped_http = copy.copy(http)
    scoped_http._HTTPClient__session = _SingleCreateSession(http._HTTPClient__session, guild.id)
    # Shallow copies share bucket dictionaries, global limiter, connector and
    # channel cache. Never replace guild._state or the bot HTTP/session in place.
    target = copy.copy(guild)
    target._state = copy.copy(guild._state)
    target._state.http = scoped_http
    return target


async def _create(guild, path, expected, create):
    gid = str(guild.id)
    token = await _claim(gid, path, expected)
    if token is None:
        return None
    # Only authoritative request rejection proves no remote channel was created.
    # Timeouts, cancellation and server errors retain pending intent indefinitely.
    try:
        channel = await create(_create_target(guild) if isinstance(guild, discord.Guild) else guild)
        # SDK channel objects must retain the original guild/state after creation.
        if isinstance(guild, discord.Guild):
            channel.guild = guild
            channel._state = guild._state
    except discord.HTTPException as exc:
        if 400 <= exc.status < 500 and exc.status not in (408, 429):
            await _record(gid, path, token, expected, 'rejected')
        raise
    await _record(gid, path, token, str(channel.id), 'created')
    if not await _persist_id(gid, path, expected, str(channel.id), token):
        logger.warning('Server status retained orphan %s in guild %s; settings changed; administrator manual action required', channel.id, gid)
        return None
    return channel


class ServerStatus(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.refresh_status.start()

    def cog_unload(self):
        self.refresh_status.cancel()

    @tasks.loop(minutes=5)
    async def refresh_status(self):
        for guild in list(self.bot.guilds):
            try:
                await self.reconcile_guild(guild)
            except Exception:
                logger.exception('Server status reconciliation failed for guild %s', guild.id)

    @refresh_status.before_loop
    async def before_refresh_status(self):
        await self.bot.wait_until_ready()

    async def reconcile_guild(self, guild):
        settings = await _read_settings(str(guild.id))
        if not settings.get('server_status_enabled'):
            return
        config = settings.get('server_status_config', {})
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except (ValueError, TypeError):
                return
        if not isinstance(config, dict) or not isinstance(config.get('metrics'), dict):
            return
        metrics = {key: item for key, item in config['metrics'].items()
                   if key in ('members', 'bots', 'channels', 'categories', 'voice')
                   and isinstance(item, dict)}
        if not any(item.get('enabled') is True for item in metrics.values()):
            return
        identifiers = [config.get('category_id')] + [item.get('channel_id') for item in metrics.values()]
        if any(value is not None and (not isinstance(value, str) or not value.isascii()
                                     or not value.isdecimal() or int(value) <= 0)
               for value in identifiers):
            return
        managed = {int(value) for value in identifiers if value is not None}
        counts = _counts(guild, managed)
        enabled = [(key, item) for key, item in metrics.items()
                   if item.get('enabled') and counts.get(key) is not None]
        if not enabled:
            return
        from i18n import tr
        overwrites = {guild.default_role: discord.PermissionOverwrite(connect=False)}
        category_id = config.get('category_id')
        try:
            category = await _resolve(guild, ('category_id',), category_id, discord.ChannelType.category)
        except RuntimeError:
            logger.warning('Server status refuses unowned category in guild %s', guild.id)
            return
        if category is None:
            category = await _create(guild, ('category_id',), category_id,
                lambda target: target.create_category(
                    tr(settings, 'server_status.category_name', default='Server Status'),
                    overwrites=overwrites, reason=REASON))
            if category is None:
                return
        categories = [c for c in guild.channels if c.type == discord.ChannelType.category]
        ordered = sorted(categories, key=lambda c: (c.position, c.id))
        at_top = config.get('position') == 'top'
        if ordered and category.id != ordered[0 if at_top else -1].id:
            await category.move(beginning=at_top, end=not at_top, reason=REASON)
        for key, item in enabled:
            name = tr(settings, 'server_status.metric_name', default='{label}: {count}',
                      label=item['label'], count=counts[key])[:100]
            channel_id = item.get('channel_id')
            path = ('metrics', key, 'channel_id')
            try:
                channel = await _resolve(guild, path, channel_id, discord.ChannelType.voice)
            except RuntimeError:
                logger.warning('Server status refuses unowned metric in guild %s: %s', guild.id, key)
                continue
            if channel is None:
                channel = await _create(guild, path, channel_id,
                    lambda target: target.create_voice_channel(
                        name, category=category, overwrites=overwrites, reason=REASON))
                if channel is None:
                    return
            else:
                changes = {}
                if channel.name != name:
                    changes['name'] = name
                if channel.category != category:
                    changes['category'] = category
                safe_overwrites = _safe_overwrites(guild, channel)
                if channel.overwrites != safe_overwrites:
                    changes['overwrites'] = safe_overwrites
                if changes:
                    await channel.edit(**changes, reason=REASON)


async def setup(bot):
    await bot.add_cog(ServerStatus(bot))
