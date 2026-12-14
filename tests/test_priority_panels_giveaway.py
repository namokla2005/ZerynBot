import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from database import events, tickets


def button(label, category='10', **kwargs):
    return dict(label=label, category_id=category, **kwargs)


def save(buttons, panel_id=None):
    panel = dict(id=panel_id, name='Help', channel_id='12')
    return tickets.save_ticket_panel('1', panel, buttons)


def ids(panel_id):
    return {b['label']: b['id'] for b in tickets.get_ticket_panel(panel_id)['buttons']}


def test_dashboard_resave_reorder_and_rename(temp_db):
    rows = [button('A'), button('B'), button('C', '20')]
    panel = save(rows)
    old = ids(panel)
    save(rows, panel)
    assert ids(panel) == old
    save([button('New', '30'), button('Renamed', style='danger'), button('A')], panel)
    current = ids(panel)
    assert current['Renamed'] == old['B'] and current['A'] == old['A']
    assert current['New'] not in old.values()
    assert asyncio.run(tickets.async_get_ticket_button(old['C'])) is None


def test_explicit_ids_stay_in_panel_and_category(temp_db):
    panel = save([button('A'), button('B')])
    old = ids(panel)
    foreign = ids(save([button('Other')]))['Other']
    save([button('First', id=foreign), button('Second', id=str(old['B'])),
          button('A', '20', id=old['A'])], panel)
    current = ids(panel)
    assert current['Second'] == old['B']
    assert {current['First'], current['A']}.isdisjoint({foreign, *old.values()})
    assert asyncio.run(tickets.async_get_ticket_button(foreign))['label'] == 'Other'
    save([button('A', id=old['A'])], panel)
    assert asyncio.run(tickets.async_get_ticket_button(old['A'])) is None


@pytest.mark.asyncio
async def test_toggle_deadline_while_draw_pending(temp_db, monkeypatch):
    connect = events._connect_async

    @asynccontextmanager
    async def frozen_clock():
        async with connect() as db:
            await db.create_function('unixepoch', 0, lambda: now)
            yield db

    monkeypatch.setattr(events, '_connect_async', frozen_clock)
    now = 99
    await events.async_create_giveaway('1', '2', '3', '4', 'Prize', 1, 100)
    assert (await events.async_toggle_giveaway_participant('3', '5'))['joined']
    now = 100
    assert await events.async_toggle_giveaway_participant('3', '5') is None
    now = 101
    assert await events.async_toggle_giveaway_participant('3', '6') is None
    row = await events.async_get_giveaway('3')
    assert row['ended'] == 0 and row['participants_json'] == '["5"]'


@pytest.mark.asyncio
@pytest.mark.parametrize('case,reply', [
    ('missing', 'already_ended'), ('ended', 'already_ended'), ('expired', 'already_ended'),
    ('race', 'already_ended'), ('role', 'role_missing'), ('join', 'join_msg'),
    ('leave', 'leave_msg'), ('failed_ack', None),
])
async def test_private_ack_before_giveaway_io(temp_db, monkeypatch, case, reply):
    from cogs import giveaway as cog

    if case != 'missing':
        deadline = 1 if case == 'expired' else int(time.time()) + 3600
        await events.async_create_giveaway('1', '2', '3', '4', 'Prize', 1, deadline,
                                           '7' if case in ('role', 'expired') else None)
    if case == 'ended':
        await events.async_update_giveaway('3', ended=1)
    if case == 'leave':
        await events.async_update_giveaway('3', participants_json='["5"]')
    calls = []

    async def defer(*, ephemeral, thinking):
        assert not calls and ephemeral and thinking
        calls.append('ack')
        if case == 'failed_ack':
            raise RuntimeError('expired interaction')

    async def fetch(msg):
        assert calls == ['ack']
        calls.append('read')
        row = await events.async_get_giveaway(msg)
        if case == 'race':
            await events.async_update_giveaway(msg, ended=1)
        return row

    async def settings(guild):
        assert calls[0] == 'ack'
        return {}

    async def send(text, *, ephemeral):
        assert ephemeral and calls[0] == 'ack'
        calls.append(text)

    async def edit(**kwargs):
        calls.append('edit')

    monkeypatch.setattr(cog, 'async_get_giveaway', fetch)
    monkeypatch.setattr(cog, 'async_get_guild_settings', settings)
    monkeypatch.setattr(cog, 'tr', lambda s, key, **kw: key)
    interaction = SimpleNamespace(
        response=SimpleNamespace(defer=defer), followup=SimpleNamespace(send=send),
        guild=SimpleNamespace(id=1, get_role=lambda i: SimpleNamespace(mention='<@&7>')),
        user=SimpleNamespace(id=5, roles=[]), message=SimpleNamespace(id=3, edit=edit))
    callback = cog.DynamicJoinView().join_btn.callback
    if case == 'failed_ack':
        with pytest.raises(RuntimeError, match='expired interaction'):
            await callback(interaction)
        assert calls == ['ack']
    else:
        await callback(interaction)
        edits = ['edit'] if case in ('join', 'leave') else []
        assert calls == ['ack', 'read', *edits, 'giveaway.' + reply]
    if case != 'missing':
        row = await events.async_get_giveaway('3')
        assert row['participants_json'] == ('["5"]' if case == 'join' else '[]')
