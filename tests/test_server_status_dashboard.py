"""Offline dashboard tests for Server Status; only temporary SQLite."""
import importlib
import json
import sqlite3
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest
from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader


@pytest.fixture(autouse=True)
def offline_only(tmp_path, monkeypatch):
    import socket
    import dotenv

    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *a, **kw: False)
    original_connect = sqlite3.connect

    def connect(target, *args, **kwargs):
        assert Path(target).resolve().is_relative_to(tmp_path.resolve()), 'Non-test SQLite forbidden'
        return original_connect(target, *args, **kwargs)

    def deny(*args, **kwargs):
        raise AssertionError('Network forbidden in dashboard tests')

    monkeypatch.setattr(sqlite3, 'connect', connect)
    monkeypatch.setattr(socket.socket, 'connect', deny)
    monkeypatch.setattr(socket, 'create_connection', deny)


@pytest.fixture
def status_app(tmp_path, monkeypatch):
    import database
    import dashboard.auth as auth
    from dashboard.extensions import _csrf_protect, csrf_token
    module = importlib.import_module('dashboard.blueprints.server_status')
    path = tmp_path / 'status.db'
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE guilds (guild_id TEXT PRIMARY KEY, server_status_enabled INTEGER NOT NULL DEFAULT 0, server_status_config TEXT NOT NULL DEFAULT '{}')")
        conn.execute("INSERT INTO guilds (guild_id) VALUES ('1')")
    monkeypatch.setattr(database.conn, 'DB_PATH', str(path))
    monkeypatch.setattr(database, 'get_guild_settings', lambda gid: {})
    monkeypatch.setattr(database, 'get_guild_modules', lambda gid: {})
    # Exercise the real token vault and authorization decorator.
    token_id = auth.store_access_token('offline-test-token')
    monkeypatch.setattr(auth, '_token_vault', {token_id: auth._token_vault[token_id]})
    monkeypatch.setattr(auth, 'get_manageable_guilds', lambda *a: pytest.fail('Unexpected network refresh'))
    app = Flask(__name__, template_folder=str(__import__('pathlib').Path(__file__).parents[1] / 'dashboard/templates'))
    app.config.update(TESTING=True, SECRET_KEY='offline-test')
    app.register_blueprint(module.bp)
    app.add_url_rule('/login', endpoint='public.login', view_func=lambda: 'login')
    app.add_url_rule('/dashboard', endpoint='guild.home', view_func=lambda: 'home')
    app.before_request(_csrf_protect)
    from i18n import tr
    app.jinja_env.globals.update(csrf_token=csrf_token, t=lambda key, **kw: tr(session.get('ui_lang', 'vi'), key, **kw))
    app.jinja_loader = ChoiceLoader([DictLoader({'base_server.html': '{% block title %}{% endblock %}{% block page_title %}{% endblock %}{% block content %}{% endblock %}'}), app.jinja_loader])
    client = app.test_client()
    with client.session_transaction() as s:
        s.update(user={'id': '2'}, oauth_token_id=token_id, guilds=[{'id': '1', 'bot_in_guild': True, 'owner': True}], guilds_fetched_at=time.time(), _csrf_token='test-csrf', ui_lang='en')
    return client, path, module


def read_state(path):
    with sqlite3.connect(path) as conn:
        row = conn.execute("SELECT server_status_enabled, server_status_config FROM guilds WHERE guild_id='1'").fetchone()
    return row[0], json.loads(row[1])


def form(**extra):
    return {'_csrf_token': 'test-csrf', 'enabled': '1', 'position': 'top', **{f'{key}_label': key.title() for key in ('members', 'bots', 'channels', 'categories', 'voice')}, 'members_enabled': '1', **extra}


def test_get_renders_five_metrics_with_explicit_csrf(status_app):
    client, path, module = status_app
    response = client.get('/dashboard/1/server-status')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'name="_csrf_token"' in html
    for key in ('members', 'bots', 'channels', 'categories', 'voice'):
        assert f'name="{key}_label"' in html
        assert f'name="{key}_enabled"' in html
    assert read_state(path) == (0, {})


def test_new_config_selects_members_and_bots_only(status_app):
    client, path, module = status_app
    from html.parser import HTMLParser

    class Inputs(HTMLParser):
        def __init__(self):
            super().__init__()
            self.inputs = {}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'input' and 'name' in attrs:
                self.inputs[attrs['name']] = attrs

    parser = Inputs()
    parser.feed(client.get('/dashboard/1/server-status').get_data(as_text=True))
    assert 'checked' not in parser.inputs['enabled']
    for key in module.METRICS:
        assert ('checked' in parser.inputs[f'{key}_enabled']) == (key in ('members', 'bots'))
    assert read_state(path) == (0, {})


@pytest.mark.parametrize('lang', ['vi', 'en', 'zh', 'es', 'pt', 'fr'])
def test_default_labels_follow_session_language(status_app, lang):
    from i18n import tr
    client, path, module = status_app
    with client.session_transaction() as s:
        s['ui_lang'] = lang
    html = client.get('/dashboard/1/server-status').get_data(as_text=True)
    class Labels(HTMLParser):
        def __init__(self):
            super().__init__()
            self.values = {}
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'input' and attrs.get('name', '').endswith('_label'):
                self.values[attrs['name']] = attrs.get('value')
    labels = Labels()
    labels.feed(html)
    for key in module.METRICS:
        assert labels.values[f'{key}_label'] == tr(lang, f'server_status.{key}')
    assert read_state(path) == (0, {})


@pytest.mark.parametrize('lang', ['vi', 'en', 'zh', 'es', 'pt', 'fr'])
def test_notice_is_translated(status_app, lang):
    from i18n import tr
    from markupsafe import escape
    client, path, module = status_app
    with client.session_transaction() as s:
        s['ui_lang'] = lang
    response = client.get('/dashboard/1/server-status')
    assert response.status_code == 200
    assert str(escape(tr(lang, 'server_status.notice'))) in response.get_data(as_text=True)


def test_saved_labels_and_disabled_selections_survive_language_change(status_app):
    client, path, module = status_app
    assert client.post('/dashboard/1/server-status', data=form(members_label='My people', members_enabled='', bots_enabled='')).status_code == 302
    before = read_state(path)
    with client.session_transaction() as s:
        s['ui_lang'] = 'vi'
    response = client.get('/dashboard/1/server-status')
    assert response.status_code == 200
    assert 'value="My people"' in response.get_data(as_text=True)
    assert module._config(json.dumps(before[1]), 'vi')['metrics']['members']['enabled'] is False
    assert module._config(json.dumps(before[1]), 'vi')['metrics']['bots']['enabled'] is False
    assert read_state(path) == before


def test_missing_vault_token_blocks_writes(status_app):
    client, path, module = status_app
    before = read_state(path)
    with client.session_transaction() as s:
        s.pop('oauth_token_id')
    response = client.post('/dashboard/1/server-status', data=form())
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/login')
    assert read_state(path) == before


def test_full_app_renders_and_saves_localized_defaults(status_app):
    from dashboard.app_factory import create_app
    from i18n import tr
    from markupsafe import escape
    client, path, module = status_app
    app = create_app()
    app.config.update(TESTING=True, SECRET_KEY='offline-test', RATELIMIT_ENABLED=False)
    full_client = app.test_client()
    with client.session_transaction() as original:
        snapshot = dict(original)
    with full_client.session_transaction() as s:
        s.update(snapshot, ui_lang='vi')
    response = full_client.get('/dashboard/1/server-status')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '<html lang="vi">' in html
    assert str(escape(tr('vi', 'server_status.notice'))) in html
    labels = {f'{key}_label': tr('vi', f'server_status.{key}') for key in module.METRICS}
    response = full_client.post('/dashboard/1/server-status', data=form(**labels, bots_enabled='1'), follow_redirects=True)
    assert response.status_code == 200
    enabled, saved = read_state(path)
    assert enabled == 1
    for key in module.METRICS:
        assert saved['metrics'][key]['label'] == labels[f'{key}_label']
        assert saved['metrics'][key]['enabled'] == (key in ('members', 'bots'))


def test_post_preserves_worker_ids_and_unknown_fields(status_app):
    client, path, module = status_app
    original = {'category_id': '900', 'position': 'bottom', 'future': 42, 'metrics': {
        'members': {'enabled': False, 'label': 'Old', 'channel_id': '901', 'future': True},
        'future_metric': {'channel_id': '902'}}}
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE guilds SET server_status_config=?', (json.dumps(original),))
    response = client.post('/dashboard/1/server-status', data=form(category_id='666', members_channel_id='667'))
    assert response.status_code == 302
    enabled, saved = read_state(path)
    assert enabled == 1
    assert saved['category_id'] == '900'
    assert saved['future'] == 42
    assert saved['position'] == 'top'
    assert saved['metrics']['members'] == {'enabled': True, 'label': 'Members', 'channel_id': '901', 'future': True}
    assert saved['metrics']['future_metric'] == {'channel_id': '902'}
    assert saved['metrics']['bots']['enabled'] is False
    assert saved['metrics']['bots']['channel_id'] is None


@pytest.mark.parametrize('changes', [
    {'position': 'middle'}, {'members_label': ''},
    {'members_label': 'x' * 81}, {'members_label': 'bad\nlabel'},
])
def test_invalid_form_is_rejected_without_writes(status_app, changes):
    client, path, module = status_app
    before = read_state(path)
    response = client.post('/dashboard/1/server-status', data=form(**changes))
    assert response.status_code == 400
    assert read_state(path) == before


def test_worker_write_committed_while_dashboard_waits_is_preserved(status_app, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    client, path, module = status_app
    waiting = Event()
    connect = module._connect_sync
    def observed_connect():
        conn = connect()
        conn.set_trace_callback(lambda sql: waiting.set() if sql == 'BEGIN IMMEDIATE' else None)
        return conn
    monkeypatch.setattr(module, '_connect_sync', observed_connect)
    with sqlite3.connect(path) as worker:
        worker.execute('BEGIN IMMEDIATE')
        worker.execute('UPDATE guilds SET server_status_config=?', (json.dumps({'category_id': '700', 'metrics': {'members': {'channel_id': '701'}}}),))
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(module._save, '1', True, 'bottom', {k: k.title() for k in module.METRICS}, {'members'})
            try:
                assert waiting.wait(5), 'Dashboard did not reach transaction'
            finally:
                worker.commit()
            future.result(timeout=10)
    enabled, saved = read_state(path)
    assert enabled == 1
    assert saved['category_id'] == '700'
    assert saved['metrics']['members']['channel_id'] == '701'
    assert saved['metrics']['members']['label'] == 'Members'


@pytest.mark.parametrize('raw', ['not json', '[]', '{"metrics":null}'])
def test_malformed_config_can_be_repaired(status_app, raw):
    client, path, module = status_app
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE guilds SET server_status_config=?', (raw,))
    assert client.get('/dashboard/1/server-status').status_code == 200
    assert client.post('/dashboard/1/server-status', data=form()).status_code == 302
    assert read_state(path)[1]['metrics']['members']['enabled'] is True


def test_labels_are_escaped_and_braces_remain_literal(status_app):
    client, path, module = status_app
    label = '<script>alert(1)</script> {count}'
    assert client.post('/dashboard/1/server-status', data=form(members_label=label)).status_code == 302
    html = client.get('/dashboard/1/server-status').get_data(as_text=True)
    assert '<script>alert(1)</script>' not in html
    assert '&lt;script&gt;' in html
    assert read_state(path)[1]['metrics']['members']['label'] == label


def test_disable_keeps_managed_ids_and_invalidates_settings_cache(status_app):
    from cache import cache
    client, path, module = status_app
    original = {'category_id': '800', 'metrics': {'members': {'channel_id': '801'}}}
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE guilds SET server_status_config=?', (json.dumps(original),))
    cache.set('settings:1', {'stale': True}, ttl=60)
    assert client.post('/dashboard/1/server-status', data=form(enabled='', members_enabled='')).status_code == 302
    enabled, saved = read_state(path)
    assert enabled == 0
    assert saved['category_id'] == '800'
    assert saved['metrics']['members']['channel_id'] == '801'
    assert saved['metrics']['members']['enabled'] is False
    assert cache.get('settings:1') is None


def test_failed_update_rolls_back(status_app):
    client, path, module = status_app
    before = read_state(path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TRIGGER fail_status BEFORE UPDATE ON guilds BEGIN SELECT RAISE(ABORT, 'failed'); END")
    with pytest.raises(sqlite3.IntegrityError):
        client.post('/dashboard/1/server-status', data=form())
    assert read_state(path) == before


def test_first_save_creates_guild_row(status_app):
    client, path, module = status_app
    with sqlite3.connect(path) as conn:
        conn.execute('DELETE FROM guilds')
    assert client.post('/dashboard/1/server-status', data=form()).status_code == 302
    enabled, saved = read_state(path)
    assert enabled == 1
    assert saved['category_id'] is None
    assert set(saved['metrics']) == set(module.METRICS)


def test_auth_and_csrf_prevent_writes(status_app):
    client, path, module = status_app
    before = read_state(path)
    assert client.post('/dashboard/1/server-status', data=form(_csrf_token='wrong')).status_code == 302
    with client.session_transaction() as s:
        s['guilds'] = []
    assert client.post('/dashboard/1/server-status', data=form()).status_code == 302
    assert read_state(path) == before
    with client.session_transaction() as s:
        s.clear()
    response = client.post('/dashboard/1/server-status', data=form())
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/login')
    assert read_state(path) == before
