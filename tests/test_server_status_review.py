"""Independent offline review: real discord.py models, isolated SQLite only."""
import asyncio
import copy
import importlib.util
import json
import socket
import sqlite3
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import discord
import pytest

ROOT = Path(__file__).parents[1]


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def rig(tmp_path, monkeypatch):
    # Never import production config, dotenv, database package or cache timer.
    original_socket_connect = socket.socket.connect
    def guarded_connect(sock, address):
        # Windows asyncio uses a loopback socketpair for its wakeup pipe.
        assert isinstance(address, tuple) and address[0] in ('127.0.0.1', '::1'), 'External network forbidden during offline review'
        return original_socket_connect(sock, address)
    def deny(*args, **kwargs):
        raise AssertionError('External network forbidden during offline review')
    monkeypatch.setattr(socket.socket, 'connect', guarded_connect)
    monkeypatch.setattr(socket, 'create_connection', deny)
    path = tmp_path / 'review.sqlite'
    original_connect = sqlite3.connect
    def connect(target, *args, **kwargs):
        assert Path(target).resolve() == path.resolve(), 'Non-test SQLite forbidden'
        return original_connect(target, *args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', connect)
    conn = load_file('review_isolated_conn', ROOT / 'database' / 'conn.py')
    conn.DB_PATH = str(path)
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE guilds (guild_id TEXT PRIMARY KEY, server_status_enabled INTEGER, server_status_config TEXT)')
    async def read(gid):
        with sqlite3.connect(path) as db:
            row = db.execute('SELECT server_status_enabled, server_status_config FROM guilds WHERE guild_id=?', (gid,)).fetchone()
        return {'server_status_enabled': row[0], 'server_status_config': json.loads(row[1])}
    package = ModuleType('database')
    package.__path__ = []
    package.async_get_guild_settings = read
    package.conn = conn
    monkeypatch.setitem(sys.modules, 'database', package)
    monkeypatch.setitem(sys.modules, 'database.conn', conn)
    async def invalidate(key):
        pass
    cache = ModuleType('cache')
    cache.cache = SimpleNamespace(adelete=invalidate)
    monkeypatch.setitem(sys.modules, 'cache', cache)
    i18n = ModuleType('i18n')
    i18n.tr = lambda settings, key, default='', **kwargs: default.format(**kwargs)
    monkeypatch.setitem(sys.modules, 'i18n', i18n)
    worker = load_file('review_server_status', ROOT / 'bot' / 'cogs' / 'server_status.py')
    # These tests exercise the reconciliation and ledger with a deterministic fake
    # HTTP transport. Real HTTPClient single-POST behavior is tested separately.
    monkeypatch.setattr(worker, '_create_target', lambda guild: guild)
    config = {'category_id': '20', 'position': 'top', 'metrics': {
        'voice': {'enabled': True, 'label': 'Voice', 'channel_id': '21'}}}
    def save(value=None, enabled=1):
        with sqlite3.connect(path) as db:
            db.execute('INSERT OR REPLACE INTO guilds VALUES (?, ?, ?)', ('1', enabled, json.dumps(config if value is None else value)))
    def stored():
        with sqlite3.connect(path) as db:
            return json.loads(db.execute('SELECT server_status_config FROM guilds').fetchone()[0])
    http = HTTP()
    state = SimpleNamespace(http=http)
    guild = discord.Guild.__new__(discord.Guild)
    guild.id = 1
    guild._state = state
    guild._channels = {}
    guild._members = {}
    guild._member_count = 0
    role = discord.Role(guild=guild, state=state, data={'id': '1', 'name': '@everyone', 'permissions': '0', 'position': 0, 'color': 0, 'hoist': False, 'managed': False, 'mentionable': False})
    guild._roles = {1: role}
    http.guild = guild
    def add(cid, kind, name, position=0, parent=None):
        data = payload(cid, kind, name, position, parent)
        channel = (discord.CategoryChannel if kind == 4 else discord.VoiceChannel)(state=state, guild=guild, data=data)
        guild._channels[cid] = channel
        return channel
    add(20, 4, 'Server Status')
    add(21, 2, 'Voice: 0', parent=20)
    save()
    asyncio.run(worker._owned('1', ('category_id',), '20'))
    def ownership(slot, cid):
        with sqlite3.connect(path) as db:
            db.execute("INSERT OR REPLACE INTO server_status_resources VALUES ('1', ?, 'fixture', 'bound', ?)", (slot, cid))
    ownership('category_id', '20')
    ownership('metrics.voice.channel_id', '21')
    def disown(slot):
        with sqlite3.connect(path) as db:
            db.execute('DELETE FROM server_status_resources WHERE slot=?', (slot,))
    def resources():
        with sqlite3.connect(path) as db:
            return db.execute('SELECT slot, state, channel_id FROM server_status_resources ORDER BY slot').fetchall()
    cog = worker.ServerStatus.__new__(worker.ServerStatus)
    return SimpleNamespace(worker=worker, cog=cog, guild=guild, http=http, config=config, save=save, stored=stored, add=add, disown=disown, resources=resources)


def payload(cid, kind, name, position=0, parent=None, overwrites=None):
    return {'id': str(cid), 'type': kind, 'name': name, 'position': position,
            'parent_id': None if parent is None else str(parent), 'bitrate': 64000,
            'user_limit': 0, 'permission_overwrites': overwrites or [
                {'id': '1', 'type': 0, 'allow': '0', 'deny': str(discord.Permissions(connect=True).value)}]}


class HTTP:
    def __init__(self):
        self.creates = []
        self.edits = []
        self.moves = []
        self.deletes = []
        self.counter = 100
        self.before_create_return = None
    async def create_channel(self, gid, kind, **kwargs):
        self.counter += 1
        self.creates.append((kind, copy.deepcopy(kwargs)))
        result = payload(self.counter, kind, kwargs['name'], parent=kwargs.get('parent_id'), overwrites=kwargs.get('permission_overwrites'))
        if self.before_create_return:
            await self.before_create_return(result)
        return result
    async def delete_channel(self, cid, **kwargs):
        self.deletes.append(cid)
        raise AssertionError('Server status must never delete channels')

    async def get_channel(self, cid):
        raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), {'code': 10003, 'message': 'Unknown Channel'})
    async def edit_channel(self, cid, **kwargs):
        self.edits.append((cid, copy.deepcopy(kwargs)))
        old = self.guild.get_channel(cid)
        return payload(cid, old.type.value, kwargs.get('name', old.name), old.position,
                       kwargs.get('parent_id', old.category_id), kwargs.get('permission_overwrites'))
    async def bulk_channel_update(self, gid, rows, **kwargs):
        self.moves.append(copy.deepcopy(rows))


def test_real_sdk_unchanged_is_idle_and_interval_is_five_minutes(rig):
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.http.creates == rig.http.edits == rig.http.moves == []
    assert rig.worker.ServerStatus.refresh_status.seconds == 0
    assert rig.worker.ServerStatus.refresh_status.minutes == 5


def test_real_sdk_missing_channel_creation_and_id_persistence(rig):
    del rig.guild._channels[21]
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    kind, kwargs = rig.http.creates[0]
    assert kind == 2 and kwargs['parent_id'] == 20
    assert kwargs['reason'] == rig.worker.REASON
    assert kwargs['permission_overwrites'][0]['type'] == 0
    assert int(kwargs['permission_overwrites'][0]['deny']) & discord.Permissions(connect=True).value
    assert rig.stored()['metrics']['voice']['channel_id'] == '101'


def test_real_sdk_edit_sends_name_parent_and_permissions(rig):
    channel = rig.guild.get_channel(21)
    channel.name = 'old'
    channel.category_id = None
    channel._overwrites = []
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.edits) == 1
    cid, kwargs = rig.http.edits[0]
    assert cid == 21 and kwargs['name'] == 'Voice: 0'
    assert kwargs['parent_id'] == 20
    assert kwargs['permission_overwrites'][0]['type'] == 0
    # Actual SDK edit returns a replacement; it does not mutate cached object.
    assert channel.name == 'old' and channel.category_id is None


def test_real_sdk_incomplete_members_are_not_published(rig):
    rig.guild._member_count = 10
    rig.config['metrics'] = {'members': {'enabled': True, 'label': 'People', 'channel_id': None},
                             'bots': {'enabled': True, 'label': 'Bots', 'channel_id': None}}
    rig.save()
    assert not rig.guild.chunked
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.http.creates == rig.http.edits == rig.http.moves == []


def test_real_sqlite_merge_preserves_concurrent_dashboard_label_and_position(rig):
    rig.config['metrics']['voice']['channel_id'] = None
    rig.config['metrics']['voice']['label'] = 'Updated dashboard label'
    rig.config['position'] = 'bottom'
    rig.save()
    assert asyncio.run(rig.worker._persist_id('1', ('metrics', 'voice', 'channel_id'), None, '300'))
    saved = rig.stored()
    assert saved['position'] == 'bottom'
    assert saved['metrics']['voice']['label'] == 'Updated dashboard label'
    assert not asyncio.run(rig.worker._persist_id('1', ('metrics', 'voice', 'channel_id'), None, '301'))


@pytest.mark.parametrize('disable', ['module', 'metric'])
def test_real_sqlite_compare_and_swap_rejects_disable(rig, disable):
    rig.config['metrics']['voice']['channel_id'] = None
    if disable == 'metric':
        rig.config['metrics']['voice']['enabled'] = False
    rig.save(enabled=0 if disable == 'module' else 1)
    assert not asyncio.run(rig.worker._persist_id('1', ('metrics', 'voice', 'channel_id'), None, '300'))


def test_cancellation_propagates_and_stops_other_guilds(rig):
    seen = []
    async def reconcile(guild):
        seen.append(guild.id)
        raise asyncio.CancelledError()
    rig.cog.bot = SimpleNamespace(guilds=[SimpleNamespace(id=1), SimpleNamespace(id=2)])
    rig.cog.reconcile_guild = reconcile
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rig.worker.ServerStatus.refresh_status.coro(rig.cog))
    assert seen == [1]


@pytest.mark.parametrize('position', ['top', 'bottom'])
def test_real_sdk_category_move_payload(rig, position):
    rig.guild.get_channel(20).position = 1
    rig.add(30, 4, 'Other', position=0 if position == 'top' else 2)
    rig.config['position'] = position
    rig.save()
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.moves) == 1
    order = [row['id'] for row in rig.http.moves[0]]
    if position == 'top':
        assert order == [20, 30]
    else:
        assert order == [30, 20]


def test_bottom_should_be_last_with_actual_sdk_reorder(rig):
    rig.add(30, 4, 'Other', position=2)
    rig.config['position'] = 'bottom'
    rig.save()
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.http.moves[0][-1]['id'] == 20


def test_foreign_voice_channel_must_not_be_modified(rig):
    rig.disown('metrics.voice.channel_id')
    rig.guild.get_channel(21).name = 'Human-created private meeting'
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.http.edits == []


def test_foreign_category_must_not_be_moved(rig):
    rig.disown('category_id')
    rig.add(30, 4, 'Other', position=2)
    rig.config['position'] = 'bottom'
    rig.save()
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.http.moves == []


def test_restart_after_create_before_persist_must_not_duplicate(rig, monkeypatch):
    del rig.guild._channels[21]
    original = rig.worker._persist_id
    async def crash(*args):
        raise asyncio.CancelledError()
    monkeypatch.setattr(rig.worker, '_persist_id', crash)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert rig.stored()['metrics']['voice']['channel_id'] == '21'
    monkeypatch.setattr(rig.worker, '_persist_id', original)
    rig.cog = rig.worker.ServerStatus.__new__(rig.worker.ServerStatus)
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1


def test_disable_during_create_retains_tracked_orphan_without_deletion(rig):
    del rig.guild._channels[21]
    async def disable(result):
        rig.save(enabled=0)
    rig.http.before_create_return = disable
    asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert rig.stored()['metrics']['voice']['channel_id'] == '21'
    assert [c.id for c in rig.guild.channels if c.id != 20] == [101]
    assert rig.http.deletes == []
    assert ('metrics.voice.channel_id', 'created', '101') in rig.resources()
    assert len(rig.http.creates) == 1
    rig.save()
    asyncio.run(rig.worker.ServerStatus.__new__(rig.worker.ServerStatus).reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert ('metrics.voice.channel_id', 'created', '101') in rig.resources()


@pytest.mark.parametrize('status', [400, 403, 404])
def test_certain_create_rejection_can_retry(rig, status):
    del rig.guild._channels[21]
    async def reject(result):
        cls = discord.Forbidden if status == 403 else discord.HTTPException
        raise cls(SimpleNamespace(status=status, reason='Rejected'), {'code': 50013, 'message': 'Rejected'})
    rig.http.before_create_return = reject
    with pytest.raises(discord.HTTPException):
        asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert ('metrics.voice.channel_id', 'rejected', '21') in rig.resources()
    rig.http.before_create_return = None
    asyncio.run(rig.worker.ServerStatus.__new__(rig.worker.ServerStatus).reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 2
    assert rig.stored()['metrics']['voice']['channel_id'] == '102'
    assert ('metrics.voice.channel_id', 'bound', '102') in rig.resources()


@pytest.mark.parametrize('failure', ['timeout', 'cancel', 408, 429, 500])
def test_uncertain_create_blocks_restart_duplicate(rig, failure, caplog):
    del rig.guild._channels[21]
    async def fail(result):
        if failure == 'timeout':
            raise TimeoutError()
        if failure == 'cancel':
            raise asyncio.CancelledError()
        raise discord.HTTPException(SimpleNamespace(status=failure, reason='Uncertain'), 'Uncertain')
    rig.http.before_create_return = fail
    expected = asyncio.CancelledError if failure == 'cancel' else TimeoutError if failure == 'timeout' else discord.HTTPException
    with pytest.raises(expected):
        asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert ('metrics.voice.channel_id', 'pending', None) in rig.resources()
    rig.http.before_create_return = None
    asyncio.run(rig.worker.ServerStatus.__new__(rig.worker.ServerStatus).reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert rig.stored()['metrics']['voice']['channel_id'] == '21'
    assert ('metrics.voice.channel_id', 'pending', None) in rig.resources()
    assert 'administrator manual action required' in caplog.text
    assert rig.http.deletes == []


def test_binding_rollback_preserves_config_and_created_ledger(rig):
    from database.conn import DB_PATH
    del rig.guild._channels[21]
    with sqlite3.connect(DB_PATH) as db:
        db.execute("CREATE TRIGGER reject_bind BEFORE UPDATE OF state ON server_status_resources WHEN NEW.state='bound' BEGIN SELECT RAISE(ABORT, 'injected bind failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match='injected bind failure'):
        asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert rig.stored()['metrics']['voice']['channel_id'] == '21'
    assert ('metrics.voice.channel_id', 'created', '101') in rig.resources()
    with sqlite3.connect(DB_PATH) as db:
        db.execute('DROP TRIGGER reject_bind')
        token = db.execute("SELECT token FROM server_status_resources WHERE slot='metrics.voice.channel_id'").fetchone()[0]
    assert asyncio.run(rig.worker._persist_id('1', ('metrics', 'voice', 'channel_id'), '21', '101', token))
    assert rig.stored()['metrics']['voice']['channel_id'] == '101'
    assert ('metrics.voice.channel_id', 'bound', '101') in rig.resources()
    assert rig.http.deletes == []


def test_ambiguous_first_creation_blocks_restart_with_empty_config_id(rig, caplog):
    rig.config['metrics']['voice']['channel_id'] = None
    rig.disown('metrics.voice.channel_id')
    rig.save()
    async def timeout(result):
        raise TimeoutError('Response lost')
    rig.http.before_create_return = timeout
    with pytest.raises(TimeoutError):
        asyncio.run(rig.cog.reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert ('metrics.voice.channel_id', 'pending', None) in rig.resources()
    rig.http.before_create_return = None
    asyncio.run(rig.worker.ServerStatus.__new__(rig.worker.ServerStatus).reconcile_guild(rig.guild))
    assert len(rig.http.creates) == 1
    assert rig.stored()['metrics']['voice']['channel_id'] is None
    assert ('metrics.voice.channel_id', 'pending', None) in rig.resources()
    assert 'administrator manual action required' in caplog.text
    assert rig.http.deletes == []
