"""Offline regressions for F01/F08/F12; run in an isolated scratch clone."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from flask import Flask
from dashboard import auth
from dashboard.blueprints import guild as routes

MANAGE_ROLES = 1 << 28


@pytest.fixture
def role_env(monkeypatch, temp_db):
    app = Flask(__name__)
    app.secret_key = 'offline-test-only'
    app.register_blueprint(routes.bp)
    role = dict(id='20', name='member', position=2, permissions='0', managed=False)
    snapshot = dict(roles=[role], owner_id='99', bot_in_guild=True,
                    bot_top_role_pos=10, bot_permissions=dict(manage_roles=True,
                    administrator=False, bitfield=str(MANAGE_ROLES)))
    actor = dict(is_owner=False, administrator=False, manage_roles=True,
                 user_top_role_pos=5, bitfield=str(MANAGE_ROLES))
    monkeypatch.setattr(auth, 'get_guild_live_structure', lambda *a, **k: snapshot)
    monkeypatch.setattr(auth, 'get_actor_guild_authority', lambda *a, **k: actor)
    monkeypatch.setattr(auth, 'get_guild_roles', lambda *a, **k: [role])
    writes = []
    for name in ('upsert_guild', 'set_module', 'set_leveling_settings', 'set_level_roles',
                 'upsert_verify_settings', 'upsert_birthday_settings_sync', 'add_economy_shop_item'):
        monkeypatch.setattr(routes.db, name, lambda *a, _name=name, **k: writes.append((_name, a, k)))
    return app, snapshot, actor, role, writes


def post(env, endpoint='autoroles', data=None):
    app = env[0]
    with app.test_request_context('/dashboard/1/' + endpoint, method='POST', data=data or {}):
        from flask import session
        session['user'] = {'id': '42'}
        return getattr(routes, 'server_' + endpoint).__wrapped__('1')


@pytest.mark.parametrize('unsafe', ['actor_permission', 'actor_hierarchy', 'bot_permission',
    'bot_hierarchy', 'managed', 'everyone', 'administrator', 'actor_bits', 'bot_bits', 'unknown', 'offline'])
def test_autoroles_reject_unsafe_without_any_write(role_env, unsafe):
    app, snapshot, actor, role, writes = role_env
    if unsafe == 'actor_permission': actor['manage_roles'] = False
    if unsafe == 'actor_hierarchy': role['position'] = 5
    if unsafe == 'bot_permission': snapshot['bot_permissions']['manage_roles'] = False
    if unsafe == 'bot_hierarchy': role['position'] = 10
    if unsafe == 'managed': role['managed'] = True
    if unsafe == 'everyone': role['is_everyone'] = True
    if unsafe == 'administrator': role['permissions'] = '8'
    if unsafe == 'actor_bits': role['permissions'] = '2'
    if unsafe == 'bot_bits':
        role['permissions'] = '2'; actor['bitfield'] = str(MANAGE_ROLES | 2)
    if unsafe == 'offline': snapshot.clear()
    rid = '999' if unsafe == 'unknown' else '20'
    from werkzeug.exceptions import HTTPException
    try:
        response = post(role_env, data={'autoroles_user': rid, 'autoroles_enabled': '1'})
        status = response[1] if isinstance(response, tuple) else response.status_code
    except HTTPException as exc:
        status = exc.code
    assert status == 403
    assert writes == []


def test_autoroles_safe_assignment_and_owner_hierarchy_exception(role_env):
    role_env[2].update(is_owner=True, user_top_role_pos=None)
    response = post(role_env, data={'autoroles_user': '20', 'autoroles_bot': '20', 'autoroles_enabled': '1'})
    assert response.status_code == 302
    assert json.loads(role_env[4][0][2]['autoroles_user']) == ['20']
    assert len(role_env[4]) == 2


@pytest.mark.parametrize('endpoint,data', [
    ('leveling', {'level_role_1': '20'}),
    ('verify', {'verified_role_id': '20'}),
    ('birthday', {'role_id': '20'}),
    ('economy_add_item', {'role_id': '20', 'name': 'test'}),
])
def test_other_assignment_routes_reject_before_writes(role_env, endpoint, data):
    role_env[3]['managed'] = True
    from werkzeug.exceptions import Forbidden
    with pytest.raises(Forbidden):
        post(role_env, endpoint, data)
    assert role_env[4] == []


@pytest.mark.parametrize('endpoint,data', [
    ('leveling', {'level_role_1': '20'}),
    ('verify', {'verified_role_id': '20', 'pending_role_id': '20'}),
    ('birthday', {'role_id': '20'}),
    ('economy_add_item', {'role_id': '20', 'name': 'member'}),
])
def test_safe_assignment_routes_save(role_env, endpoint, data):
    response = post(role_env, endpoint, data)
    assert response.status_code == 302
    assert role_env[4]


@pytest.mark.parametrize('field,value', [('message_xp_min', '-1'), ('message_xp_max', '-1'),
    ('voice_xp', '-1'), ('message_xp_min', 'garbage'), ('voice_xp', '1.5'),
    ('message_xp_max', '9223372036854775808'), ('message_xp_min', '50')])
def test_invalid_xp_rejected_without_partial_writes(role_env, field, value):
    data = dict(message_xp_min='15', message_xp_max='25', voice_xp='10')
    data[field] = value
    response = post(role_env, 'leveling', data)
    assert (response[1] if isinstance(response, tuple) else response.status_code) == 400
    assert role_env[4] == []


def test_valid_xp_zero_and_equal_bounds_save(role_env):
    response = post(role_env, 'leveling', dict(message_xp_min='0', message_xp_max='0', voice_xp='0'))
    assert response.status_code == 302
    settings = role_env[4][0][1][1]
    assert settings['message_xp_min'] == settings['message_xp_max'] == settings['voice_xp'] == 0


@pytest.mark.parametrize('kind', ['channels', 'roles'])
def test_cache_burst_persists_final_state_and_cleans_up(monkeypatch, kind):
    from cogs import events
    async def scenario():
        cog = events.Events(NS(_sb_active_guilds=set()))
        cog.CHANNEL_REFRESH_DEBOUNCE = .02
        guild = NS(id=1, value='first')
        writes = []
        async def cache(gid, rows): writes.append(rows)
        monkeypatch.setattr(events, 'async_cache_' + kind, cache)
        monkeypatch.setattr(cog, '_serialize_' + kind, lambda g: g.value)
        refresh = getattr(cog, '_refresh_' + kind)
        await refresh(guild)
        guild.value = 'middle'; await refresh(guild)
        await asyncio.sleep(.01)
        guild.value = 'final'; await refresh(guild)
        await asyncio.sleep(.08)
        assert writes == ['first', 'final']
        await cog.cog_unload()
        assert not cog._cache_refresh_tasks
    asyncio.run(scenario())


@pytest.mark.parametrize('unsafe', [None, 'administrator', 'managed', 'everyone', 'hierarchy', 'permissions', 'missing_manage_roles'])
def test_autoroles_runtime_rechecks_live_role_safety(monkeypatch, unsafe):
    from cogs import events
    import discord
    async def scenario():
        role = NS(id=20, position=2, managed=False,
                  permissions=discord.Permissions.none(), is_default=lambda: unsafe == 'everyone')
        if unsafe == 'administrator': role.permissions.administrator = True
        if unsafe == 'managed': role.managed = True
        if unsafe == 'hierarchy': role.position = 10
        if unsafe == 'permissions': role.permissions.kick_members = True
        perms = discord.Permissions(MANAGE_ROLES if unsafe != 'missing_manage_roles' else 0)
        guild = NS(id=1, me=NS(guild_permissions=perms, top_role=NS(position=10)), get_role=lambda rid: role)
        member = NS(guild=guild, bot=False, add_roles=AsyncMock())
        monkeypatch.setattr(events, 'async_is_module_enabled', AsyncMock(side_effect=lambda gid, mod: mod == 'autoroles'))
        monkeypatch.setattr(events, 'async_get_guild_settings', AsyncMock(return_value={'autoroles_enabled': 1, 'autoroles_user': '[20]'}))
        await events.Events(NS()).on_member_join(member)
        assert member.add_roles.await_count == (1 if unsafe is None else 0)
    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['channels', 'roles'])
def test_cache_write_failure_retries_without_another_event(monkeypatch, kind):
    from cogs import events
    async def scenario():
        cog = events.Events(NS(_sb_active_guilds=set()))
        cog.CHANNEL_REFRESH_DEBOUNCE = .02
        writes = []
        attempts = []
        async def cache(gid, rows):
            attempts.append(rows)
            if len(attempts) == 1:
                raise RuntimeError('transient isolated DB failure')
            writes.append(rows)
        monkeypatch.setattr(events, 'async_cache_' + kind, cache)
        monkeypatch.setattr(cog, '_serialize_' + kind, lambda g: g.value)
        await getattr(cog, '_refresh_' + kind)(NS(id=1, value='final'))
        await asyncio.sleep(.06)
        assert writes == ['final']
        assert len(attempts) == 2
        await cog.cog_unload()
    asyncio.run(scenario())


@pytest.mark.parametrize('lifecycle', ['remove', 'unload', 'builder'])
def test_cache_pending_refresh_lifecycle(monkeypatch, lifecycle):
    from cogs import events
    async def scenario():
        bot = NS(_sb_active_guilds=set())
        cog = events.Events(bot); cog.CHANNEL_REFRESH_DEBOUNCE = .02
        guild = NS(id=1, value='first'); writes = []
        async def cache(gid, rows): writes.append(rows)
        monkeypatch.setattr(events, 'async_cache_channels', cache)
        monkeypatch.setattr(events, 'async_remove_guild', AsyncMock())
        monkeypatch.setattr(cog, '_serialize_channels', lambda g: g.value)
        await cog._refresh_channels(guild)
        guild.value = 'final'
        if lifecycle == 'builder': bot._sb_active_guilds.add('1')
        await cog._refresh_channels(guild)
        if lifecycle == 'remove':
            await cog.on_guild_remove(guild)
            # A queued listener must not recreate the cache after guild deletion.
            await cog._refresh_channels(guild)
        if lifecycle == 'unload': await cog.cog_unload()
        await asyncio.sleep(.06)
        assert writes == ['first']
        if lifecycle == 'builder':
            bot._sb_active_guilds.clear()
            await asyncio.sleep(.06)
            assert writes == ['first', 'final']
        await cog.cog_unload()
        assert not cog._cache_refresh_tasks
    asyncio.run(scenario())
