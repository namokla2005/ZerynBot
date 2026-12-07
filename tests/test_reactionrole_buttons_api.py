"""Offline HTTP contract tests; no production dotenv, SQLite, or Discord access."""
import copy
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask


@pytest.fixture
def env(monkeypatch, tmp_path):
    import dotenv
    import requests
    monkeypatch.setattr(dotenv, 'load_dotenv', lambda *a, **k: False)
    monkeypatch.setenv('PYTHON_DOTENV_DISABLED', '1')
    monkeypatch.setenv('FLASK_SECRET_KEY', 'offline-test-key-only')
    monkeypatch.setenv('ADMIN_PASSWORD', 'offline-test-password-only')
    monkeypatch.setattr(sqlite3, 'connect', Mock(side_effect=AssertionError('SQLite forbidden')))
    monkeypatch.setattr(requests.sessions.Session, 'request', Mock(side_effect=AssertionError('Network forbidden')))
    from dashboard import api as routes
    from dashboard import auth
    import database
    old_path = database.get_db_path()
    database.set_db_path(str(tmp_path / 'isolated.db'))
    monkeypatch.setattr(routes.limiter, 'enabled', False)
    app = Flask(__name__)
    app.secret_key = 'test-only'
    app.config.update(TESTING=True)
    app.register_blueprint(routes.api)
    monkeypatch.setattr(auth, 'get_access_token', lambda: 'offline-token')
    monkeypatch.setattr(routes.db, 'get_guild_settings', lambda *a: {})
    monkeypatch.setattr(auth, 'channel_belongs_to_guild', lambda g, c: str(c) == '10')
    role = dict(id='20', name='member', position=2, permissions='0', managed=False)
    snapshot = dict(roles=[role], bot_in_guild=True, bot_top_role_pos=10,
                    bot_permissions=dict(manage_roles=True, bitfield=str(1 << 28)))
    actor = dict(manage_roles=True, user_top_role_pos=5, bitfield=str(1 << 28))
    monkeypatch.setattr(auth, 'get_guild_live_structure', lambda *a, **k: snapshot)
    monkeypatch.setattr(auth, 'get_actor_guild_authority', lambda *a, **k: actor)
    panel = dict(id=7, guild_id='1', mode='buttons', channel_id='10', name='roles',
                 title='Pick', message_id='90', items=[dict(id=31, role_id='20',
                 emoji='🍎', label='Apple', style='success')])
    events = []
    monkeypatch.setattr(routes.db, 'get_reaction_roles_panel', lambda p, g: copy.deepcopy(panel) if str(p) == '7' and g == '1' else None)
    save = Mock(return_value=7)
    monkeypatch.setattr(routes.db, 'save_reaction_roles_panel', save)
    def bind(p, g, m, *, expected_panel):
        assert expected_panel == panel
        events.append(('bind', p, g, m))
        panel['message_id'] = m
        return True
    binding = Mock(side_effect=bind)
    monkeypatch.setattr(routes.db, 'update_reaction_roles_message_id', binding)
    def post(url, **kwargs):
        events.append(('post', url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {'id': '91'}, text='ok')
    transport = Mock(side_effect=post)
    monkeypatch.setattr(routes.requests, 'post', transport)
    monkeypatch.setattr(routes.requests, 'delete', lambda url, **k: events.append(('delete', url)))
    reactions = Mock()
    monkeypatch.setattr(routes.requests, 'put', reactions)
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user={'id': '42'}, guilds=[dict(id='1', bot_in_guild=True)], guilds_fetched_at=time.time())
    yield SimpleNamespace(**locals())
    database.set_db_path(old_path)


def send(env, panel_id=7):
    return env.client.post(f'/api/guild/1/reactionroles/{panel_id}/send')


@pytest.fixture
def real_env(request, monkeypatch, tmp_path):
    """Real persistence, restricted to this test's DB; REST remains mocked."""
    import database
    connect = sqlite3.connect
    names = ('get_reaction_roles_panel', 'save_reaction_roles_panel',
             'update_reaction_roles_message_id')
    real = {name: getattr(database, name) for name in names}
    env = request.getfixturevalue('env')
    path = database.get_db_path()
    def isolated_connect(database_path, *args, **kwargs):
        assert str(database_path) == path
        return connect(database_path, *args, **kwargs)
    monkeypatch.setattr(sqlite3, 'connect', isolated_connect)
    for name, function in real.items():
        monkeypatch.setattr(env.routes.db, name, function)
    database.init_db()
    data = dict(env.panel)
    data.pop('id')
    panel_id = database.save_reaction_roles_panel('1', data, data['items'])
    database.update_reaction_roles_message_id(panel_id, '1', '90')
    env.panel = database.get_reaction_roles_panel(panel_id, '1')
    return env


@pytest.mark.parametrize('change', ['channel_id', 'title', 'mode', 'role_id', 'label'])
def test_real_db_save_during_post_conflicts_without_retiring_old(real_env, change):
    env = real_env
    def post(url, **kwargs):
        current = env.routes.db.get_reaction_roles_panel(env.panel['id'], '1')
        if change in ('role_id', 'label'):
            current['items'][0][change] = '21' if change == 'role_id' else 'Changed'
        else:
            current[change] = {'channel_id': '11', 'title': 'Changed', 'mode': 'reaction'}[change]
        env.routes.db.save_reaction_roles_panel('1', current, current['items'])
        return SimpleNamespace(status_code=200, json=lambda: {'id': '91'})
    env.transport.side_effect = post
    response = send(env, env.panel['id'])
    assert response.status_code == 409
    assert env.routes.db.get_reaction_roles_panel(env.panel['id'], '1')['message_id'] == '90'
    assert [e[1] for e in env.events if e[0] == 'delete'] == [
        'https://discord.com/api/v10/channels/10/messages/91']


def test_real_db_concurrent_sends_loser_cannot_delete_winner(real_env):
    env = real_env
    calls = []
    def post(url, **kwargs):
        calls.append(kwargs['json'])
        if len(calls) == 1:
            winner = send(env, env.panel['id'])
            assert winner.status_code == 200
            assert winner.json['message_id'] == '92'
            return SimpleNamespace(status_code=200, json=lambda: {'id': '91'})
        return SimpleNamespace(status_code=200, json=lambda: {'id': '92'})
    env.transport.side_effect = post
    response = send(env, env.panel['id'])
    assert response.status_code == 409
    assert env.routes.db.get_reaction_roles_panel(env.panel['id'], '1')['message_id'] == '92'
    assert [e[1] for e in env.events if e[0] == 'delete'] == [
        'https://discord.com/api/v10/channels/10/messages/90',
        'https://discord.com/api/v10/channels/10/messages/91']


def test_real_db_identical_save_during_post_keeps_posted_controls(real_env):
    import asyncio
    env = real_env
    def post(url, **kwargs):
        current = env.routes.db.get_reaction_roles_panel(env.panel['id'], '1')
        env.routes.db.save_reaction_roles_panel('1', current, current['items'])
        return SimpleNamespace(status_code=200, json=lambda: {'id': '91'})
    env.transport.side_effect = post
    assert send(env, env.panel['id']).status_code == 200
    item_id = env.panel['items'][0]['id']
    assert asyncio.run(env.routes.db.async_get_reaction_role_button(
        env.panel['id'], item_id, '1', '10', '91')) is not None


def test_buttons_send_actual_payload_and_safe_replace(env):
    response = send(env)
    assert response.status_code == 200
    payload = env.transport.call_args.kwargs['json']
    assert payload['allowed_mentions'] == {'parse': []}
    assert payload['components'] == [{'type': 1, 'components': [dict(type=2, style=3,
        label='Apple', emoji={'name': '🍎'}, custom_id='rr:7:31')]}]
    assert [e[0] for e in env.events] == ['post', 'bind', 'delete']
    assert env.panel['message_id'] == '91'
    env.reactions.assert_not_called()


def save(env, panel=None, items=None):
    return env.client.post('/api/guild/1/reactionroles', json={
        'panel': panel if panel is not None else {k: v for k, v in env.panel.items() if k not in ('items', 'message_id')},
        'items': env.panel['items'] if items is None else items})


@pytest.mark.parametrize('case', ['mode', 'count', 'label', 'empty', 'style', 'url', 'role', 'emoji', 'shape'])
@pytest.mark.parametrize('endpoint', ['save', 'send'])
def test_shared_validation_rejects_malformed(env, case, endpoint):
    item = env.panel['items'][0]
    if case == 'mode': env.panel['mode'] = 'link'
    if case == 'count': env.panel['items'] *= 26
    if case == 'label': item['label'] = 'x' * 81
    if case == 'empty': item.update(label='', emoji='')
    if case == 'style': item['style'] = 'link'
    if case == 'url': item['url'] = 'https://example.com'
    if case == 'role': item['role_id'] = 'fake'
    if case == 'emoji': item['emoji'] = 'fake emoji'
    if case == 'shape': env.panel['items'] = [None]
    response = save(env) if endpoint == 'save' else send(env)
    assert response.status_code == 400
    env.save.assert_not_called()
    env.transport.assert_not_called()


def test_builder_rows_custom_unicode_label_only_and_numeric_ids():
    from reaction_role_components import build_reaction_role_components
    items = [dict(id=i + 30, role_id='20', label='Role', style='primary', emoji='') for i in range(25)]
    items[0].update(emoji='<a:dance:123456>', label='')
    items[1]['emoji'] = '👨‍👩‍👧‍👦'
    rows = build_reaction_role_components(dict(id=7, mode='buttons', items=items))
    assert len(rows) == 5 and all(len(r['components']) == 5 for r in rows)
    assert rows[0]['components'][0] == dict(type=2, style=1, custom_id='rr:7:30', emoji=dict(id='123456', name='dance', animated=True))
    assert rows[0]['components'][1]['emoji'] == {'name': '👨‍👩‍👧‍👦'}
    assert rows[-1]['components'][-1]['custom_id'] == 'rr:7:54'


@pytest.mark.parametrize('bad_id', ['oops', '7:8', True, None, 1.5])
def test_builder_rejects_non_numeric_persisted_ids(bad_id):
    from reaction_role_components import build_reaction_role_components
    with pytest.raises(ValueError):
        build_reaction_role_components(dict(id=bad_id, mode='buttons', items=[dict(id=31, role_id='20', label='Role')]))


@pytest.mark.parametrize('endpoint', ['save', 'send'])
@pytest.mark.parametrize('unsafe', ['offline', 'actor', 'bot', 'hierarchy', 'managed', 'everyone', 'admin', 'unknown', 'channel'])
def test_authority_fail_closed(env, endpoint, unsafe):
    if unsafe == 'offline': env.snapshot.clear()
    if unsafe == 'actor': env.actor['manage_roles'] = False
    if unsafe == 'bot': env.snapshot['bot_permissions']['manage_roles'] = False
    if unsafe == 'hierarchy': env.role['position'] = 5
    if unsafe == 'managed': env.role['managed'] = True
    if unsafe == 'everyone': env.role['is_everyone'] = True
    if unsafe == 'admin': env.role['permissions'] = '8'
    if unsafe == 'unknown': env.panel['items'][0]['role_id'] = '999'
    if unsafe == 'channel': env.panel['channel_id'] = '99'
    response = save(env) if endpoint == 'save' else send(env)
    assert response.status_code == 403
    env.save.assert_not_called()
    env.transport.assert_not_called()
    assert env.panel['message_id'] == '90'


@pytest.mark.parametrize('endpoint', ['save', 'send'])
def test_scoped_missing_panel_404_precedes_validation(env, endpoint):
    env.panel.update(id=999, mode='invalid')
    env.monkeypatch.setattr(env.routes.db, 'get_reaction_roles_panel', lambda *a: None)
    response = save(env) if endpoint == 'save' else send(env, 999)
    assert response.status_code == 404
    env.save.assert_not_called()
    env.transport.assert_not_called()


@pytest.mark.parametrize('endpoint', ['save', 'send'])
def test_unauthenticated_denied(env, endpoint):
    with env.client.session_transaction() as session: session.clear()
    response = save(env) if endpoint == 'save' else send(env)
    assert response.status_code == 401
    env.transport.assert_not_called()
    env.save.assert_not_called()


@pytest.mark.parametrize('failure', ['false', 'exception', 'unconfirmed'])
def test_binding_failure_compensates_new_and_preserves_old(env, failure):
    if failure == 'false': env.binding.side_effect = lambda *a, **k: False
    if failure == 'exception': env.binding.side_effect = RuntimeError('DB unavailable')
    if failure == 'unconfirmed': env.binding.side_effect = lambda *a, **k: True
    response = send(env)
    assert response.status_code == (409 if failure == 'false' else 500)
    assert env.panel['message_id'] == '90'
    deletes = [e[1] for e in env.events if e[0] == 'delete']
    assert deletes == ['https://discord.com/api/v10/channels/10/messages/91']


@pytest.mark.parametrize('failure', ['http', 'exception', 'missing_id'])
def test_send_failure_preserves_old(env, failure):
    if failure == 'http': env.transport.side_effect = lambda *a, **k: SimpleNamespace(status_code=403, json=lambda: {'message': 'denied'}, text='denied')
    if failure == 'exception': env.transport.side_effect = RuntimeError('offline')
    if failure == 'missing_id': env.transport.side_effect = lambda *a, **k: SimpleNamespace(status_code=200, json=lambda: {}, text='')
    assert send(env).status_code >= 400
    assert env.panel['message_id'] == '90'
    assert not any(e[0] == 'delete' for e in env.events)
    env.binding.assert_not_called()


@pytest.mark.parametrize('emoji', ['⌘', '☒', 'abc🍎', '🍎abc', ':smile:', '<:bad:no>', '🍎🍎', '1', '\u200d', '🜁'])
def test_fake_emoji_rejected_by_builder(emoji):
    from reaction_role_components import parse_reaction_role_emoji
    with pytest.raises(ValueError):
        parse_reaction_role_emoji(emoji)


def test_save_label_only_normalizes_defaults_for_storage(env):
    response = save(env, items=[{'role_id': '20', 'label': 'Member'}])
    assert response.status_code == 200
    stored = env.save.call_args.args[2][0]
    assert stored['emoji'] == ''
    assert stored['label'] == 'Member' and stored['style'] == 'secondary'


@pytest.mark.parametrize('data', [None, [], 'bad', {'panel': []}, {'panel': None}, {'items': None}])
def test_bad_json_shapes_return_400(env, data):
    response = env.client.post('/api/guild/1/reactionroles', json=data)
    assert response.status_code == 400
    env.save.assert_not_called()


def test_absent_mode_keeps_legacy_reaction_send(env):
    env.panel.pop('mode')
    env.panel['items'][0]['emoji'] = '<a:dance:123456>'
    assert send(env).status_code == 200
    payload = env.transport.call_args.kwargs['json']
    assert 'components' not in payload
    assert payload['allowed_mentions'] == {'parse': []}
    assert '/reactions/dance%3A123456/@me' in env.reactions.call_args.args[0]


def test_save_absent_mode_is_explicit_legacy_default(env):
    env.panel.pop('mode')
    assert save(env).status_code == 200
    assert env.save.call_args.args[1]['mode'] == 'reaction'


@pytest.mark.parametrize('emoji', ['🀄', '🃏', '🅰️', '🆎', '🈁', '🈲', '🇻🇳', '1️⃣', '❤️', '👍🏽'])
def test_valid_unicode_emoji_sequences(emoji):
    from reaction_role_components import parse_reaction_role_emoji
    assert parse_reaction_role_emoji(emoji) == {'name': emoji}


def test_send_25_buttons_has_five_rows_with_persisted_item_ids(env):
    env.panel['items'] = [dict(id=i + 100, role_id='20', label=f'Role {i}') for i in range(25)]
    assert send(env).status_code == 200
    rows = env.transport.call_args.kwargs['json']['components']
    assert len(rows) == 5 and all(len(row['components']) == 5 for row in rows)
    assert rows[4]['components'][4]['custom_id'] == 'rr:7:124'


@pytest.mark.parametrize('bad_id', [None, True, 'bad', '7:1', 2.5])
def test_send_rejects_invalid_persisted_item_id(env, bad_id):
    env.panel['items'][0]['id'] = bad_id
    assert send(env).status_code == 400
    env.transport.assert_not_called()


def test_foreign_guild_access_denied(env):
    assert env.client.post('/api/guild/2/reactionroles/7/send').status_code == 403
    env.transport.assert_not_called()


@pytest.mark.parametrize('name', [None, '', '   ', [], 42])
def test_save_rejects_missing_or_invalid_panel_name(env, name):
    env.panel['name'] = name
    assert save(env).status_code == 400
    env.save.assert_not_called()
