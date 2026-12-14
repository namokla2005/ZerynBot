"""Exercise dashboard forms against the production SQLite schema, offline."""
import asyncio
import re
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import MOCK_GUILD_ID as GID, authed_client

ROLE = '222222222222222222'
BASE = f'/dashboard/{GID}'


@pytest.fixture()
def dashboard(client, temp_db, monkeypatch):
    import database as db
    from cache import cache
    from dashboard import auth

    monkeypatch.setattr(auth.config, 'TOKEN', '')
    monkeypatch.setattr(auth, '_guild_roles_cache', {})
    snapshot = {
        'bot_in_guild': True, 'bot_top_role_pos': 5,
        'bot_permissions': {'administrator': True, 'bitfield': 8},
        'roles': [{'id': ROLE, 'name': 'Cake', 'position': 1, 'permissions': '0'}],
    }
    monkeypatch.setattr(auth, 'get_guild_live_structure', Mock(return_value=snapshot))
    monkeypatch.setattr(auth, 'get_actor_guild_authority', Mock(return_value={'is_owner': True, 'bitfield': 8}))
    client.environ_base['HTTP_X_CSRF_TOKEN'] = authed_client(client)
    cache.clear()
    yield db
    cache.clear()


def test_cached_roles_render(client, dashboard, temp_db):
    from dashboard import auth

    colors = [('#00aBcD', 0xABCD), ('ffffff', 0xFFFFFF), (None, 0), ('bad!', 0), ('#1000000', 0), ('-1', 0)]
    with sqlite3.connect(temp_db) as conn:
        conn.executemany(
            'INSERT INTO guild_roles(guild_id, role_id, role_name, color_hex, position) VALUES (?,?,?,?,?)',
            [(GID, str(int(ROLE) + i), f'Role{i}', color, i) for i, (color, _) in enumerate(colors)],
        )
    page = client.get(BASE + '/reactionroles')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    roles = {r['name']: r['color'] for r in auth.get_guild_roles(GID)}
    for i, (_, expected) in enumerate(colors):
        assert roles[f'Role{i}'] == expected
        display = f'#{expected:06x}' if expected else '#99aab5'
        assert re.search(rf'name: "Role{i}",\s*color: "{display}"', html)


def test_birthday_role_round_trip(client, dashboard, temp_db):
    with sqlite3.connect(temp_db) as conn:
        conn.executemany('INSERT INTO guild_roles(guild_id, role_id, role_name) VALUES (?,?,?)',
                         [(GID, ROLE, 'Cake'), (GID, GID, '@everyone')])
    dashboard.upsert_birthday_settings_sync(GID, role_id=ROLE, gift_xp=50)
    page = client.get(BASE + '/birthday')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    selected = re.search(r'<option value="(\d+)" selected>\s*@Cake\s*</option>', html)
    assert selected and selected[1] == ROLE
    assert '@@everyone' not in html
    assert client.post(BASE + '/birthday', data={'role_id': selected[1], 'gift_xp': '75'}).status_code == 302
    settings = dashboard.get_birthday_settings_sync(GID)
    assert (settings['role_id'], settings['gift_xp']) == (ROLE, 75)
    assert client.post(BASE + '/birthday', data={'role_id': GID}).status_code == 403


@pytest.mark.parametrize('value,expected', [('current', 'current'), ('', None), ('123', '123'), ('456', None)])
def test_leveling_mode(client, dashboard, monkeypatch, value, expected):
    from dashboard import auth

    lookup = Mock(return_value={'123'})
    monkeypatch.setattr(auth, 'get_guild_channel_ids', lookup)
    assert client.post(BASE + '/leveling', data={'announce_channel_id': value}).status_code == 302
    assert dashboard.get_leveling_settings(GID)['announce_channel_id'] == expected
    if value in ('current', ''):
        lookup.assert_not_called()
    else:
        lookup.assert_called_once_with(GID)
    if value == 'current':
        assert '<option value="current" selected>' in client.get(BASE + '/leveling').get_data(as_text=True)


@pytest.mark.parametrize('field,value', [('description', 'Hello'), ('image', 'https://example.org/p.png'), ('footer', 'Bye')])
def test_titleless_command_sends_embed(client, dashboard, monkeypatch, field, value):
    from cogs import customcommands as cog

    data = {'trigger': 'ping', f'embed_{field}': value, 'embed_color': '#5865f2'}
    assert client.post(BASE + '/customcommands/add', data=data).status_code == 302
    monkeypatch.setattr(cog, 'async_is_module_enabled', AsyncMock(return_value=True))
    message = SimpleNamespace(
        content='ping', guild=SimpleNamespace(id=int(GID), name='Test', member_count=1),
        author=SimpleNamespace(bot=False, display_name='Test', name='Test', mention='@Test'),
        channel=SimpleNamespace(name='test', mention='#test', send=AsyncMock()),
    )
    asyncio.run(cog.CustomCommands(None).on_message(message))
    message.channel.send.assert_awaited_once()
    embed = message.channel.send.await_args.kwargs['embed']
    assert {'description': embed.description, 'image': embed.image.url, 'footer': embed.footer.text}[field] == value


@pytest.mark.parametrize('extra', [{}, {'embed_image': 'invalid'}, {'embed_description': 'x' * 4097}])
def test_unusable_command_is_not_saved(client, dashboard, extra):
    data = {'trigger': 'ping', 'response_text': ' ', 'embed_description': '\t', 'embed_color': '#5865f2', **extra}
    assert client.post(BASE + '/customcommands/add', data=data).status_code == 302
    assert not dashboard.get_custom_commands(GID)
