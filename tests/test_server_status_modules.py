"""Offline module integration: guilds.server_status_enabled is canonical."""
import asyncio
import json
import sqlite3
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    import socket
    import dotenv
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *a, **kw: False)
    monkeypatch.setenv('FLASK_SECRET_KEY', 'offline-test-secret')
    monkeypatch.setenv('ADMIN_PASSWORD', 'offline-test-admin')
    original = sqlite3.connect
    def connect(path, *args, **kwargs):
        assert Path(path).resolve().is_relative_to(tmp_path.resolve()), 'Production DB forbidden'
        return original(path, *args, **kwargs)
    def deny(*a, **kw):
        raise AssertionError('Network forbidden')
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(asyncio.events, 'new_event_loop', lambda: loop)
    monkeypatch.setattr(sqlite3, 'connect', connect)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket, 'create_connection', deny)
    import database
    from cache import cache
    path = tmp_path / 'modules.db'
    monkeypatch.setattr(database.conn, 'DB_PATH', str(path))
    cache.clear()
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE guilds (guild_id TEXT PRIMARY KEY, server_status_enabled INTEGER NOT NULL DEFAULT 0, server_status_config TEXT NOT NULL DEFAULT '{}')")
        conn.execute('CREATE TABLE guild_modules (guild_id TEXT, module_name TEXT, enabled INTEGER, PRIMARY KEY(guild_id, module_name))')
    yield path
    if not loop.is_closed():
        loop.close()
    cache.clear()


def test_module_read_uses_one_snapshot_query(isolated, monkeypatch):
    import database.guilds as guilds
    statements = []
    original = guilds._connect_sync
    def connect():
        conn = original()
        conn.set_trace_callback(statements.append)
        return conn
    monkeypatch.setattr(guilds, '_connect_sync', connect)
    assert guilds.get_guild_modules('1')['server_status'] is False
    selects = [sql for sql in statements if sql.lstrip().upper().startswith('SELECT')]
    assert len(selects) == 1


@pytest.mark.parametrize('enabled', [0, 1])
@pytest.mark.parametrize('reader', ['sync', 'async'])
def test_module_state_uses_existing_feature_column(isolated, enabled, reader):
    import database as db
    with sqlite3.connect(isolated) as conn:
        conn.execute('INSERT INTO guilds VALUES (?, ?, ?)', ('1', enabled, '{"category_id":"900"}'))
        conn.execute('INSERT INTO guild_modules VALUES (?, ?, ?)', ('1', 'server_status', 1-enabled))
    modules = db.get_guild_modules('1') if reader == 'sync' else asyncio.run(db.async_get_guild_modules('1'))
    assert modules.get('server_status') is bool(enabled)


def test_unconfigured_status_is_registered_and_disabled(isolated):
    import database as db
    assert 'server_status' in db.DEFAULT_MODULES
    assert db.get_guild_modules('1')['server_status'] is False
    assert asyncio.run(db.async_is_module_enabled('1', 'server_status')) is False


@pytest.mark.parametrize('enabled', [False, True])
def test_module_toggle_updates_canonical_column_and_preserves_config(isolated, enabled):
    import database as db
    from cache import cache
    raw = '{"category_id":"900","metrics":{"members":{"channel_id":"901"}}}'
    with sqlite3.connect(isolated) as conn:
        conn.execute('INSERT INTO guilds VALUES (?, ?, ?)', ('1', int(not enabled), raw))
    db.get_guild_modules('1')
    db.get_guild_settings('1')
    assert db.set_module('1', 'server_status', enabled) is True
    with sqlite3.connect(isolated) as conn:
        assert conn.execute('SELECT server_status_enabled, server_status_config FROM guilds').fetchone() == (int(enabled), raw)
    assert db.get_guild_modules('1')['server_status'] is enabled
    assert bool(db.get_guild_settings('1')['server_status_enabled']) is enabled


def test_settings_save_invalidates_module_state(isolated):
    import database as db
    from dashboard.blueprints.server_status import _save, METRICS
    assert db.get_guild_modules('1')['server_status'] is False
    _save('1', True, 'top', {key: key.title() for key in METRICS}, {'members'})
    assert db.get_guild_modules('1')['server_status'] is True


@pytest.mark.parametrize('enabled', [False, True])
def test_dashboard_surfaces_share_status_state(isolated, enabled):
    import database as db
    from flask import Flask, render_template
    from html.parser import HTMLParser
    from dashboard.api import api
    from dashboard.blueprints.server_status import bp
    from i18n import tr
    app = Flask(__name__, template_folder=str(Path(__file__).parents[1] / 'dashboard/templates'))
    app.config.update(TESTING=True, SECRET_KEY='offline')
    app.register_blueprint(api)
    app.register_blueprint(bp)
    app.url_build_error_handlers.append(lambda error, endpoint, values: '/offline/' + endpoint)
    app.jinja_env.filters['guild_icon_url'] = lambda guild: None
    app.jinja_env.globals.update(t=lambda key, **kw: tr('en', key, **kw), csrf_token=lambda: 'offline')
    assert db.set_module('1', 'server_status', enabled)

    class Elements(HTMLParser):
        def __init__(self):
            super().__init__()
            self.elements = []
        def handle_starttag(self, tag, attrs):
            self.elements.append((tag, dict(attrs)))

    with app.test_request_context('/'):
        context = dict(guild_id='1', guild={'name': 'Offline'}, user={}, avatar=None, modules=db.get_guild_modules('1'), active_page='overview', current_ui_lang='en', available_languages={'en': 'English'}, meta={}, raw_stats=[], recent_events=[], channel_map={}, guild_settings={}, roles=[], saved_admin_roles=[])
        for template in ('server.html', 'modules.html'):
            html = render_template(template, **context)
            parser = Elements()
            parser.feed(html)
            dots = [a for tag, a in parser.elements if 'nav-dot-server_status' in a.get('class', '').split()]
            assert len(dots) == 1
            assert ('on' in dots[0]['class'].split()) is enabled
            if template == 'modules.html':
                toggles = [a for tag, a in parser.elements if tag == 'input' and a.get('data-module') == 'server_status']
                assert len(toggles) == 1
                assert ('checked' in toggles[0]) is enabled
            else:
                links = [a for tag, a in parser.elements if tag == 'a' and a.get('href') == '/dashboard/1/server-status' and 'fast-card-link' in a.get('class', '')]
                assert len(links) == 1


@pytest.mark.parametrize('enabled', [False, True])
def test_api_toggle_and_settings_form_share_canonical_state(isolated, enabled):
    import time
    import database as db
    from flask import Flask
    from dashboard.api import api
    from dashboard.blueprints.server_status import bp, METRICS
    from dashboard import auth
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='offline')
    app.register_blueprint(api)
    app.register_blueprint(bp)
    token_id = auth.store_access_token('offline-test-token')
    client = app.test_client()
    with client.session_transaction() as s:
        s.update(user={'id': '2'}, oauth_token_id=token_id, guilds=[{'id': '1', 'bot_in_guild': True, 'owner': True}], guilds_fetched_at=time.time(), ui_lang='en')
    response = client.post('/api/guild/1/modules/server_status', json={'enabled': enabled})
    assert response.status_code == 200
    assert response.get_json() == {'ok': True, 'enabled': enabled}
    assert client.get('/api/guild/1/modules').get_json()['server_status'] is enabled
    initial = json.loads(db.get_guild_settings('1')['server_status_config'])
    if enabled:
        from i18n import tr
        assert {key for key, item in initial['metrics'].items() if item['enabled']} == {'members', 'bots'}
        assert initial['metrics']['members']['label'] == tr('vi', 'server_status.members')
    else:
        assert initial == {}
    data = {'enabled': '' if enabled else '1', 'position': 'bottom', **{f'{key}_label': key.title() for key in METRICS}}
    assert client.post('/dashboard/1/server-status', data=data).status_code == 302
    assert client.get('/api/guild/1/modules').get_json()['server_status'] is (not enabled)
    assert bool(db.get_guild_settings('1')['server_status_enabled']) is (not enabled)
    assert client.post('/api/guild/1/modules/unknown', json={'enabled': True}).status_code == 400
    with client.session_transaction() as s:
        s['guilds'] = []
    assert client.post('/api/guild/1/modules/server_status', json={'enabled': enabled}).status_code == 403
    assert bool(db.get_guild_settings('1')['server_status_enabled']) is (not enabled)


@pytest.mark.parametrize('existing', [False, True])
def test_module_toggle_initializes_unconfigured_guild(isolated, existing):
    import database as db
    from i18n import tr
    if existing:
        with sqlite3.connect(isolated) as conn:
            conn.execute("INSERT INTO guilds (guild_id) VALUES ('1')")
    assert db.set_module('1', 'server_status', True) is True
    with sqlite3.connect(isolated) as conn:
        enabled, raw = conn.execute('SELECT server_status_enabled, server_status_config FROM guilds').fetchone()
    config = json.loads(raw)
    assert enabled == 1
    assert config['position'] == 'top'
    assert config['category_id'] is None
    assert set(config['metrics']) == {'members', 'bots', 'channels', 'categories', 'voice'}
    for key, metric in config['metrics'].items():
        assert metric == {'enabled': key in ('members', 'bots'), 'label': tr('vi', f'server_status.{key}'), 'channel_id': None}
    assert db.set_module('1', 'server_status', False)
    assert db.set_module('1', 'server_status', True)
    with sqlite3.connect(isolated) as conn:
        assert conn.execute('SELECT server_status_config FROM guilds').fetchone()[0] == raw


@pytest.mark.parametrize('lang', ['vi', 'en', 'zh', 'es', 'pt', 'fr', 'unknown'])
def test_initial_defaults_use_guild_language(isolated, lang):
    import database as db
    from i18n import tr
    with sqlite3.connect(isolated) as conn:
        conn.execute("ALTER TABLE guilds ADD COLUMN language TEXT DEFAULT 'vi'")
        conn.execute('INSERT INTO guilds (guild_id, language) VALUES (?, ?)', ('1', lang))
    assert db.set_module('1', 'server_status', True)
    config = json.loads(db.get_guild_settings('1')['server_status_config'])
    for key, metric in config['metrics'].items():
        assert metric['label'] == tr(lang, f'server_status.{key}')


@pytest.mark.parametrize('raw', [
    '{"metrics":{}}',
    '{"metrics":{"members":{"enabled":false},"bots":{"enabled":false}}}',
    '{"category_id":"900","future":42,"metrics":{"future_metric":{"channel_id":"901"}}}',
    '{"position":"bottom"}', 'null', '[]', 'not json',
])
def test_toggle_preserves_every_nonempty_or_invalid_config(isolated, raw):
    import database as db
    with sqlite3.connect(isolated) as conn:
        conn.execute('INSERT INTO guilds VALUES (?, ?, ?)', ('1', 0, raw))
    for enabled in (True, False, True):
        assert db.set_module('1', 'server_status', enabled)
        with sqlite3.connect(isolated) as conn:
            assert conn.execute('SELECT server_status_enabled, server_status_config FROM guilds').fetchone() == (int(enabled), raw)


def test_disable_does_not_initialize_empty_config(isolated):
    import database as db
    assert db.set_module('1', 'server_status', False)
    with sqlite3.connect(isolated) as conn:
        assert conn.execute('SELECT server_status_enabled, server_status_config FROM guilds').fetchone() == (0, '{}')


def test_toggle_preserves_configuration_committed_by_waiting_writer(isolated, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import database.guilds as guilds
    waiting = Event()
    connect = guilds._connect_sync

    def observed_connect():
        conn = connect()
        conn.set_trace_callback(lambda sql: waiting.set() if sql == 'BEGIN IMMEDIATE' else None)
        return conn

    monkeypatch.setattr(guilds, '_connect_sync', observed_connect)
    raw = '{"category_id":"900","future":42,"metrics":{"members":{"enabled":false,"channel_id":"901"}}}'
    with sqlite3.connect(isolated) as writer:
        writer.execute("INSERT INTO guilds (guild_id) VALUES ('1')")
        writer.commit()
        writer.execute('BEGIN IMMEDIATE')
        writer.execute('UPDATE guilds SET server_status_config=?', (raw,))
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(guilds.set_module, '1', 'server_status', True)
            try:
                assert waiting.wait(5), 'Toggle did not reach write transaction'
            finally:
                writer.commit()
            assert future.result(timeout=10)
    with sqlite3.connect(isolated) as conn:
        assert conn.execute('SELECT server_status_enabled, server_status_config FROM guilds').fetchone() == (1, raw)


def test_initialization_and_enable_roll_back_together(isolated):
    import database as db
    with sqlite3.connect(isolated) as conn:
        conn.execute("INSERT INTO guilds (guild_id) VALUES ('1')")
        conn.execute("CREATE TRIGGER fail_enable BEFORE UPDATE OF server_status_enabled ON guilds BEGIN SELECT RAISE(ABORT, 'failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match='failed'):
        db.set_module('1', 'server_status', True)
    with sqlite3.connect(isolated) as conn:
        assert conn.execute('SELECT server_status_enabled, server_status_config FROM guilds').fetchone() == (0, '{}')
