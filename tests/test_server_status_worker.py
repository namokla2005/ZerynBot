"""Offline server status worker regression tests; no production DB or Discord."""
import asyncio
import copy
import importlib.util
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest


def load_worker():
    path = Path(__file__).parents[1] / 'bot' / 'cogs' / 'server_status.py'
    assert path.exists(), 'Server status worker is not implemented'
    spec = importlib.util.spec_from_file_location('status_worker_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def setup_storage(worker, state, tmp_path, monkeypatch):
    import database.conn
    path = tmp_path / 'worker.sqlite'
    monkeypatch.setattr(database.conn, 'DB_PATH', str(path))
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE guilds (guild_id TEXT PRIMARY KEY, server_status_enabled INTEGER, server_status_config TEXT)')
        db.execute('INSERT INTO guilds VALUES (?, ?, ?)', ('1', 1, json.dumps(state['server_status_config'])))
    asyncio.run(worker._owned('1', ('category_id',), None))
    config = state['server_status_config']
    slots = [('category_id', config.get('category_id'))] + [
        ('metrics.' + key + '.channel_id', item.get('channel_id'))
        for key, item in config['metrics'].items()]
    with sqlite3.connect(path) as db:
        for slot, cid in slots:
            if cid is not None:
                db.execute("INSERT INTO server_status_resources VALUES ('1', ?, 'fixture', 'bound', ?)", (slot, cid))
    async def read(gid):
        with sqlite3.connect(path) as db:
            enabled, raw = db.execute('SELECT server_status_enabled, server_status_config FROM guilds WHERE guild_id=?', (gid,)).fetchone()
        return {'server_status_enabled': enabled, 'server_status_config': json.loads(raw)}
    monkeypatch.setattr(worker, '_read_settings', read)


@pytest.mark.parametrize('first, second', [(500, 200), (500, 403), (502, 200), (504, 200), (524, 200), ('reset', 200), (429, 200)])
def test_sdk_create_sends_one_post(first, second, monkeypatch, tmp_path):
    from discord.http import HTTPClient
    worker = load_worker()
    state = {'server_status_config': {'category_id': None, 'metrics': {}}}
    setup_storage(worker, state, tmp_path, monkeypatch)

    async def run():
        calls = []
        class Response:
            def __init__(self, status):
                self.status, self.reason = status, 'fixture'
                self.headers = {'content-type': 'application/json', 'Via': 'fixture',
                                'X-Ratelimit-Bucket': 'create', 'X-Ratelimit-Limit': '10',
                                'X-Ratelimit-Remaining': '9', 'X-Ratelimit-Reset-After': '0'}
            async def text(self, **kwargs):
                if self.status == 200:
                    return json.dumps({'id': '100', 'type': 4, 'name': 'Status', 'position': 0, 'permission_overwrites': []})
                return json.dumps({'message': 'fixture', 'code': 0, 'retry_after': 0})
            async def __aenter__(self):
                if self.status == 'reset':
                    raise OSError(10054, 'fixture connection reset')
                return self
            async def __aexit__(self, *args):
                return False
        class Session:
            def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return Response(first if len(calls) == 1 else second)
        http = HTTPClient(asyncio.get_running_loop())
        session = Session()
        http._HTTPClient__session = session
        http.token = 'synthetic-test-token'
        http._global_over = asyncio.Event()
        http._global_over.set()
        sdk_state = SimpleNamespace(http=http)
        guild = object.__new__(discord.Guild)
        guild.id, guild._state, guild._channels = 1, sdk_state, {}
        try:
            await worker._create(guild, ('category_id',), None,
                                 lambda target=guild: target.create_category('Status', reason=worker.REASON))
        except (RuntimeError, discord.HTTPException, OSError):
            pass
        assert len(calls) == 1, 'SDK replayed a non-idempotent channel POST'
        assert calls[0][0] == 'POST'
        assert calls[0][2]['headers']['Authorization'] == 'Bot synthetic-test-token'
        assert calls[0][2]['headers']['X-Audit-Log-Reason'] == 'server-status%3Areconcile'
        assert guild._state is sdk_state and sdk_state.http is http
        assert http._HTTPClient__session is session
        with sqlite3.connect(tmp_path / 'worker.sqlite') as db:
            assert db.execute('SELECT state FROM server_status_resources').fetchone() == ('pending',)
        assert await worker._claim('1', ('category_id',), None) is None
    asyncio.run(run())


@pytest.mark.parametrize('kind', [4, 2])
def test_sdk_success_shares_limiters_and_restores_channel_state(kind, monkeypatch, tmp_path):
    from discord.http import HTTPClient, Route
    worker = load_worker()
    setup_storage(worker, {'server_status_config': {'category_id': None, 'metrics': {}}}, tmp_path, monkeypatch)

    async def run():
        calls = []
        entered, release = asyncio.Event(), asyncio.Event()
        class Response:
            status, reason = 200, 'OK'
            headers = {'content-type': 'application/json', 'X-Ratelimit-Bucket': 'create',
                       'X-Ratelimit-Limit': '10', 'X-Ratelimit-Remaining': '8',
                       'X-Ratelimit-Reset-After': '0'}
            async def __aenter__(self):
                entered.set()
                await release.wait()
                return self
            async def __aexit__(self, *args):
                return False
            async def text(self, **kwargs):
                return json.dumps({'id': '100', 'type': kind, 'name': 'Status', 'position': 0,
                                   'permission_overwrites': [], 'bitrate': 64000, 'user_limit': 0})
        class Session:
            def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return Response()
        http = HTTPClient(asyncio.get_running_loop())
        session = Session()
        http._HTTPClient__session = session
        http._global_over = asyncio.Event()
        http._global_over.set()
        state = SimpleNamespace(http=http)
        guild = object.__new__(discord.Guild)
        guild.id, guild._state, guild._channels = 1, state, {}
        async def create(target):
            if kind == 4:
                return await target.create_category('Status', reason=worker.REASON)
            return await target.create_voice_channel('Status', reason=worker.REASON)
        task = asyncio.create_task(worker._create(guild, ('category_id',), None, create))
        await asyncio.wait_for(entered.wait(), 2)
        assert guild._state is state and state.http is http
        assert http._HTTPClient__session is session
        scoped = worker._create_target(guild)
        assert scoped._state.http._buckets is http._buckets
        assert scoped._state.http._bucket_hashes is http._bucket_hashes
        assert scoped._state.http._global_over is http._global_over
        ordinary = asyncio.create_task(http.request(Route('GET', '/users/@me')))
        await asyncio.sleep(0)
        release.set()
        channel, _ = await asyncio.gather(task, ordinary)
        assert [method for method, _, _ in calls].count('POST') == 1
        assert [method for method, _, _ in calls].count('GET') == 1
        assert calls[0][2]['allow_redirects'] is False
        assert channel.guild is guild and channel._state is state
        assert guild._channels[channel.id] is channel
        assert http._bucket_hashes['POST /guilds/{guild_id}/channels'] == 'create'
        with sqlite3.connect(tmp_path / 'worker.sqlite') as db:
            assert db.execute('SELECT state, channel_id FROM server_status_resources').fetchone() == ('bound', '100')
    asyncio.run(run())


def test_disabled_worker_never_mutates(monkeypatch):
    worker = load_worker()
    async def read(guild_id):
        return {'server_status_enabled': False}
    monkeypatch.setattr(worker, '_read_settings', read)
    guild = SimpleNamespace(id=1)
    cog = worker.ServerStatus.__new__(worker.ServerStatus)
    asyncio.run(cog.reconcile_guild(guild))


def test_all_metrics_disabled_never_inspects_or_mutates_channels(monkeypatch):
    worker = load_worker()
    async def read(gid):
        return {'server_status_enabled': True, 'server_status_config': {
            'metrics': {'voice': {'enabled': False, 'label': 'Voice', 'channel_id': None}}}}
    monkeypatch.setattr(worker, '_read_settings', read)
    asyncio.run(worker.ServerStatus.__new__(worker.ServerStatus).reconcile_guild(SimpleNamespace(id=1)))


def test_counts_exclude_managed_channels_and_incomplete_members():
    worker = load_worker()
    guild = SimpleNamespace(
        chunked=True, members=[SimpleNamespace(bot=False), SimpleNamespace(bot=True)],
        channels=[SimpleNamespace(id=1, type=discord.ChannelType.text),
                  SimpleNamespace(id=2, type=discord.ChannelType.voice),
                  SimpleNamespace(id=3, type=discord.ChannelType.category),
                  SimpleNamespace(id=4, type=discord.ChannelType.category),
                  SimpleNamespace(id=5, type=discord.ChannelType.voice)],
    )
    assert worker._counts(guild, {4, 5}) == {
        'members': 1, 'bots': 1, 'channels': 3, 'categories': 1, 'voice': 1}
    guild.chunked = False
    counts = worker._counts(guild, {4, 5})
    assert counts['members'] is None and counts['bots'] is None


class Channel:
    def __init__(self, guild, cid, kind, name, category=None, position=0, overwrites=None):
        self.guild, self.id, self.type, self.name = guild, cid, kind, name
        self.category, self.position = category, position
        self.overwrites = overwrites or {}
        self.edits = []

    async def move(self, beginning=False, end=False, **kwargs):
        others = [c.position for c in self.guild.channels if c.type == self.type]
        self.position = 0 if beginning else max(others) + 1

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        for key, value in kwargs.items():
            if key != 'reason':
                setattr(self, key, value)
        return self


class Guild:
    id = 1
    chunked = True
    def __init__(self):
        self.default_role = object()
        self.me = None
        self.members = [SimpleNamespace(bot=False), SimpleNamespace(bot=True)]
        self.channels = [Channel(self, 10, discord.ChannelType.text, 'chat')]
        self.created = []

    def get_channel(self, cid):
        return next((c for c in self.channels if c.id == cid), None)

    async def fetch_channel(self, cid):
        raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'),
                               {'code': 10003, 'message': 'Unknown Channel'})

    async def create_category(self, name, **kwargs):
        return self.create(discord.ChannelType.category, name, kwargs)

    async def create_voice_channel(self, name, **kwargs):
        return self.create(discord.ChannelType.voice, name, kwargs)

    def create(self, kind, name, kwargs):
        channel = Channel(self, 100 + len(self.created), kind, name,
                          kwargs.get('category'), overwrites=kwargs.get('overwrites'))
        self.channels.append(channel)
        self.created.append((channel, kwargs))
        return channel


def test_creates_enabled_metrics_persists_ids_and_restart_is_idle(monkeypatch, tmp_path):
    worker = load_worker()
    state = {'server_status_enabled': True, 'language': 'en', 'server_status_config': {
        'category_id': None, 'position': 'top', 'metrics': {
            'members': {'enabled': True, 'label': 'People', 'channel_id': None},
            'voice': {'enabled': False, 'label': 'Voice', 'channel_id': None}}}}
    setup_storage(worker, state, tmp_path, monkeypatch)
    guild = Guild()
    async def run():
        await worker.ServerStatus.__new__(worker.ServerStatus).reconcile_guild(guild)
        assert len(guild.created) == 2
        category, voice = [c for c, _ in guild.created]
        assert voice.name == 'People: 1'
        assert voice.category is category
        assert voice.overwrites[guild.default_role].connect is False
        assert all(kwargs['reason'].startswith(worker.REASON) for _, kwargs in guild.created)
        voice.edits.clear()
        await worker.ServerStatus.__new__(worker.ServerStatus).reconcile_guild(guild)
        assert len(guild.created) == 2
        assert voice.edits == []
    asyncio.run(run())


def test_conditional_id_write_preserves_dashboard_fields(tmp_path, monkeypatch):
    import json
    import sqlite3
    import database
    worker = load_worker()
    path = tmp_path / 'status.db'
    config = {'category_id': None, 'position': 'bottom', 'metrics': {
        'members': {'enabled': True, 'label': 'Dashboard edit', 'channel_id': None}}}
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE guilds (guild_id TEXT PRIMARY KEY, server_status_enabled INTEGER, server_status_config TEXT)')
        db.execute('INSERT INTO guilds VALUES (?, ?, ?)', ('1', 1, json.dumps(config)))
    monkeypatch.setattr(database.conn, 'DB_PATH', str(path))
    async def run():
        assert await worker._persist_id('1', ('metrics', 'members', 'channel_id'), None, '123')
        assert not await worker._persist_id('1', ('metrics', 'members', 'channel_id'), None, '456')
    asyncio.run(run())
    with sqlite3.connect(path) as db:
        saved = json.loads(db.execute('SELECT server_status_config FROM guilds').fetchone()[0])
    assert saved['position'] == 'bottom'
    assert saved['metrics']['members'] == {'enabled': True, 'label': 'Dashboard edit', 'channel_id': '123'}


def test_task_lifecycle_and_guild_failure_isolation(monkeypatch):
    worker = load_worker()
    from discord.ext import commands
    assert issubclass(worker.ServerStatus, commands.Cog)
    assert worker.ServerStatus.refresh_status.minutes == 5
    seen = []
    async def reconcile(guild):
        seen.append(guild.id)
        if guild.id == 1:
            raise RuntimeError('isolated failure')
    cog = worker.ServerStatus.__new__(worker.ServerStatus)
    cog.bot = SimpleNamespace(guilds=[SimpleNamespace(id=1), SimpleNamespace(id=2)])
    cog.reconcile_guild = reconcile
    asyncio.run(worker.ServerStatus.refresh_status.coro(cog))
    assert seen == [1, 2]


def test_permissions_deny_role_connect_without_dropping_other_overwrites():
    worker = load_worker()
    guild = Guild()
    role = object()
    channel = Channel(guild, 20, discord.ChannelType.voice, 'status', overwrites={
        role: discord.PermissionOverwrite(connect=True, view_channel=True),
        guild.default_role: discord.PermissionOverwrite(connect=False)})
    result = worker._safe_overwrites(guild, channel)
    assert result[role].connect is False
    assert result[role].view_channel is True
    assert channel.overwrites[role].connect is True


def test_reconcile_repairs_permissions_and_excludes_disabled_status_channels(monkeypatch, tmp_path):
    worker = load_worker()
    guild = Guild()
    role = object()
    category = Channel(guild, 20, discord.ChannelType.category, 'Status', position=3)
    voice = Channel(guild, 21, discord.ChannelType.voice, 'Channels: 1', category, overwrites={
        guild.default_role: discord.PermissionOverwrite(connect=False),
        role: discord.PermissionOverwrite(connect=True, view_channel=True)})
    disabled = Channel(guild, 22, discord.ChannelType.voice, 'Disabled', category)
    guild.channels.extend([category, voice, disabled])
    state = {'server_status_enabled': True, 'server_status_config': {
        'category_id': '20', 'position': 'top', 'metrics': {
            'channels': {'enabled': True, 'label': 'Channels', 'channel_id': '21'},
            'voice': {'enabled': False, 'label': 'Voice', 'channel_id': '22'}}}}
    setup_storage(worker, state, tmp_path, monkeypatch)
    asyncio.run(worker.ServerStatus.__new__(worker.ServerStatus).reconcile_guild(guild))
    assert voice.overwrites[role].connect is False
    assert voice.overwrites[role].view_channel is True
    assert 'name' not in voice.edits[0]
    assert disabled.edits == []
    assert sorted((c for c in guild.channels if c.type == discord.ChannelType.category),
                  key=lambda c: (c.position, c.id))[0] is category
    assert len(voice.edits) == 1
    assert guild.created == []


def test_read_settings_bypasses_stale_cached_toggle(monkeypatch):
    worker = load_worker()
    from cache import cache
    seen = []
    async def invalidate(key):
        seen.append(key)
    async def read(gid):
        assert seen == ['settings:1']
        return {'server_status_enabled': False}
    monkeypatch.setattr(cache, 'adelete', invalidate)
    monkeypatch.setattr(worker, 'async_get_guild_settings', read)
    assert asyncio.run(worker._read_settings('1')) == {'server_status_enabled': False}


def test_extension_setup_registers_cog(monkeypatch):
    worker = load_worker()
    seen = []
    monkeypatch.setattr(type(worker.ServerStatus.refresh_status), 'start', lambda self: None)
    async def add_cog(cog):
        seen.append(cog)
    asyncio.run(worker.setup(SimpleNamespace(add_cog=add_cog)))
    assert len(seen) == 1
    assert isinstance(seen[0], worker.ServerStatus)


def test_deleted_channel_recovery_and_bottom_position(monkeypatch, tmp_path):
    worker = load_worker()
    guild = Guild()
    category = Channel(guild, 20, discord.ChannelType.category, 'Status')
    other = Channel(guild, 30, discord.ChannelType.category, 'Other', position=4)
    guild.channels.extend([category, other])
    state = {'server_status_enabled': True, 'server_status_config': {
        'category_id': '20', 'position': 'bottom', 'metrics': {
            'voice': {'enabled': True, 'label': 'Voice', 'channel_id': '999'}}}}
    setup_storage(worker, state, tmp_path, monkeypatch)
    async def run():
        cog = worker.ServerStatus.__new__(worker.ServerStatus)
        await cog.reconcile_guild(guild)
        assert len(guild.created) == 1
        channel = guild.created[0][0]
        assert channel.name == 'Voice: 0'
        assert category.position > other.position
        await cog.reconcile_guild(guild)
        assert len(guild.created) == 1
        assert channel.edits == []
    asyncio.run(run())


def test_id_write_rejects_disabled_metric(tmp_path, monkeypatch):
    import json
    import sqlite3
    import database
    worker = load_worker()
    path = tmp_path / 'disabled.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE guilds (guild_id TEXT PRIMARY KEY, server_status_enabled INTEGER, server_status_config TEXT)')
        db.execute('INSERT INTO guilds VALUES (?, ?, ?)', ('1', 1, json.dumps({
            'metrics': {'voice': {'enabled': False, 'channel_id': None}}})))
    monkeypatch.setattr(database.conn, 'DB_PATH', str(path))
    assert not asyncio.run(worker._persist_id('1', ('metrics', 'voice', 'channel_id'), None, '123'))


@pytest.mark.parametrize('config', [None, 'broken', [], {'metrics': None},
    {'category_id': 'invalid', 'metrics': {}},
    {'metrics': {'voice': {'enabled': True, 'channel_id': 'invalid'}}}])
def test_malformed_config_is_idle(config, monkeypatch):
    worker = load_worker()
    async def read(gid):
        return {'server_status_enabled': True, 'server_status_config': config}
    monkeypatch.setattr(worker, '_read_settings', read)
    asyncio.run(worker.ServerStatus.__new__(worker.ServerStatus).reconcile_guild(SimpleNamespace(id=1)))
