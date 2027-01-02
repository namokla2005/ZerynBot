"""Regression tests for audit follow-ups COM-4, COM-6, COM-7, COM-8 and MOD-8."""
import asyncio
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import database


# ─── COM-4: concurrent / pending proposals cannot create two marriages ─────────

def test_pending_proposal_becomes_invalid_after_partner_marries(temp_db, monkeypatch):
    from cogs import fun as fun_mod

    async def fake_gif(_kind):
        return None, None

    cog = SimpleNamespace(_get_gif=fake_gif)
    sent = []

    class Response:
        def __init__(self):
            self.send_message = AsyncMock(side_effect=lambda *a, **k: sent.append((a, k)))
            self.edit_message = AsyncMock()

    # A(1) proposed to B(2)
    view_ab = fun_mod.MarryView(SimpleNamespace(id=1, mention="<@1>"),
                                SimpleNamespace(id=2, mention="<@2>"), {}, cog)
    inter_ab = SimpleNamespace(guild=SimpleNamespace(id=7), user=SimpleNamespace(id=2), response=Response())
    asyncio.run(view_ab.accept.callback(inter_ab))

    # C(3) also proposed to B(2) while single
    view_cb = fun_mod.MarryView(SimpleNamespace(id=3, mention="<@3>"),
                                SimpleNamespace(id=2, mention="<@2>"), {}, cog)
    inter_cb = SimpleNamespace(guild=SimpleNamespace(id=7), user=SimpleNamespace(id=2), response=Response())
    asyncio.run(view_cb.accept.callback(inter_cb))

    assert asyncio.run(database.async_get_marriage("7", "2")) is not None
    assert asyncio.run(database.async_get_marriage("7", "3")) is None
    assert inter_cb.response.send_message.await_count == 1
    args, kwargs = inter_cb.response.send_message.await_args
    assert args[0] == fun_mod.tr({}, "fun.marry_proposal_invalid")
    assert kwargs.get("ephemeral") is True

    with database.get_db_connection() as conn:
        count = conn.execute("SELECT COUNT(*) FROM user_marriages WHERE guild_id = '7'").fetchone()[0]
    assert count == 1


def test_atomic_marriage_insert_only_once_for_shared_member(temp_db):
    async def run():
        first, second = await asyncio.gather(
            database.async_create_marriage("9", "11", "22"),
            database.async_create_marriage("9", "22", "33"),
        )
        assert sorted([bool(first), bool(second)]) == [False, True], (first, second)
        assert (await database.async_get_marriage("9", "22")) is not None
        if first:
            assert (await database.async_get_marriage("9", "33")) is None
        else:
            assert (await database.async_get_marriage("9", "11")) is None
        with database.get_db_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM user_marriages WHERE guild_id = '9'").fetchone()[0] == 1
        # Other guild is independent
        other = await database.async_create_marriage("10", "22", "33")
        assert other
    asyncio.run(run())


# ─── COM-6: deleted higher milestone must not strip lower reward ──────────────

class _Role:
    def __init__(self, rid, position):
        self.id = rid
        self.position = position

    def __lt__(self, other):
        return self.position < other.position

    def __le__(self, other):
        return self.position <= other.position

    def __ge__(self, other):
        return self.position >= other.position

    def __eq__(self, other):
        return isinstance(other, _Role) and self.id == other.id


class _Member:
    def __init__(self, guild, roles):
        self.guild = guild
        self.id = 42
        self.roles = list(roles)
        self.calls = []

    async def add_roles(self, *roles, reason=None):
        self.calls.append(("add", [r.id for r in roles]))

    async def remove_roles(self, *roles, reason=None):
        self.calls.append(("remove", [r.id for r in roles]))


def _guild_with_roles(role_map):
    guild = SimpleNamespace(id=5)
    guild.get_role = lambda rid: role_map.get(rid)
    guild.me = SimpleNamespace(
        top_role=_Role(999, 100),
        guild_permissions=SimpleNamespace(manage_roles=True),
    )
    return guild


def test_deleted_high_level_role_does_not_remove_lower_role(monkeypatch):
    from cogs import leveling as lvl
    role5 = _Role(5, 10)
    guild = _guild_with_roles({5: role5})  # level 10 role deleted on Discord
    member = _Member(guild, [role5])
    obj = object.__new__(lvl.Leveling)
    monkeypatch.setattr(lvl, "async_get_level_roles", AsyncMock(return_value={"5": "5", "10": "10"}))
    asyncio.run(obj._handle_level_up(member, 9, 10, {"stack_rewards": 0}))
    assert member.calls == [], "deleted higher milestone must keep the existing lower reward"


def test_valid_replacement_role_replaces_lower_role(monkeypatch):
    from cogs import leveling as lvl
    role5, role10 = _Role(5, 10), _Role(10, 20)
    guild = _guild_with_roles({5: role5, 10: role10})
    member = _Member(guild, [role5])
    obj = object.__new__(lvl.Leveling)
    monkeypatch.setattr(lvl, "async_get_level_roles", AsyncMock(return_value={"5": "5", "10": "10"}))
    asyncio.run(obj._handle_level_up(member, 9, 10, {"stack_rewards": 0}))
    assert member.calls == [("add", [10]), ("remove", [5])]


# ─── COM-7: /sell resolves translated/original names and rejects ambiguity ────

def test_sell_accepts_translated_and_original_names(temp_db, monkeypatch):
    from cogs import economy as eco

    async def fake_settings(_gid):
        return {"language": "en"}

    monkeypatch.setattr(eco, "async_get_guild_settings", fake_settings)
    monkeypatch.setattr(eco, "async_get_economy_settings", AsyncMock(return_value={}))

    async def run():
        for index, query in enumerate(("Common Carp", "🐟 Cá Chép Đồng")):
            uid = str(100 + index)
            await database.async_add_inventory_item(
                "1", uid, "ca_chep", "🐟 Cá Chép Đồng", "fish", "common", 1, 35
            )
            ctx = SimpleNamespace(
                guild=SimpleNamespace(id=1),
                author=SimpleNamespace(id=uid, display_name="Tester", display_avatar=SimpleNamespace(url="x")),
                send=AsyncMock(),
            )
            await eco.Economy.sell.callback(SimpleNamespace(), ctx, query, 1)
            item = await database.async_get_inventory_item("1", uid, "ca_chep")
            assert item is None, f"query {query!r} should have sold ca_chep"
            wallet = (await database.async_get_economy_user("1", uid))["wallet"]
            assert wallet == 35
            embed = ctx.send.await_args.kwargs.get("embed")
            assert isinstance(embed, discord.Embed)
    asyncio.run(run())


def test_sell_ambiguous_name_requires_explicit_choice(temp_db, monkeypatch):
    from cogs import economy as eco

    monkeypatch.setattr(eco, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    monkeypatch.setattr(eco, "async_get_economy_settings", AsyncMock(return_value={}))

    async def run():
        await database.async_add_inventory_item("2", "7", "id_a", "Twin Item", "fish", "common", 1, 10)
        await database.async_add_inventory_item("2", "7", "id_b", "Twin Item", "fish", "common", 1, 20)
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=2),
            author=SimpleNamespace(id="7", display_name="Tester", display_avatar=SimpleNamespace(url="x")),
            send=AsyncMock(),
        )
        await eco.Economy.sell.callback(SimpleNamespace(), ctx, "Twin Item", 1)
        args, kwargs = ctx.send.await_args
        assert args[0] == eco.tr({"language": "en"}, "economy.sell_ambiguous_item")
        assert kwargs.get("ephemeral") is True
        assert (await database.async_get_inventory_item("2", "7", "id_a"))["quantity"] == 1
        assert (await database.async_get_inventory_item("2", "7", "id_b"))["quantity"] == 1
    asyncio.run(run())


# ─── COM-8: many winners stay within Discord limits and permanent errors stop ─

def _giveaway_harness(monkeypatch, channel):
    from cogs import giveaway as gw_mod
    monkeypatch.setattr(gw_mod, "async_get_guild_settings", AsyncMock(return_value={}))
    obj = object.__new__(gw_mod.Giveaway)
    obj.bot = SimpleNamespace(get_channel=lambda _: channel)
    return gw_mod, obj


def test_many_winners_stay_within_message_and_embed_limits(temp_db, monkeypatch):
    from cogs import giveaway as gw_mod

    message = SimpleNamespace(edit=AsyncMock(), jump_url="https://example.invalid/3")
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message), send=AsyncMock())
    mod, obj = _giveaway_harness(monkeypatch, channel)
    monkeypatch.setattr(gw_mod, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))

    winners_ids = [str(10**17 + i) for i in range(100)]
    asyncio.run(database.async_create_giveaway("1", "2", "3", "4", "Short", 100, int(time.time()) - 1))
    asyncio.run(database.async_update_giveaway("3", participants_json=json.dumps(winners_ids)))

    async def run():
        gw = await database.async_get_giveaway("3")
        await obj.roll_giveaway(gw)
        final = await database.async_get_giveaway("3")
        assert final["announced_at"] > 0
        assert channel.send.await_count == 1
        text = channel.send.await_args.args[0]
        assert len(text) <= 2000, f"congrats message too long: {len(text)}"
        embed = message.edit.await_args.kwargs["embed"]
        assert len(embed.description) <= 4096
        assert "+100 more" not in text and "more" in text
    asyncio.run(run())


def test_permanent_content_error_does_not_retry_forever(temp_db, monkeypatch):
    from cogs import giveaway as gw_mod

    resp = SimpleNamespace(status=400, reason="Bad Request")
    error = discord.HTTPException(resp, "Invalid Form Body")
    message = SimpleNamespace(edit=AsyncMock(side_effect=error), jump_url="https://example.invalid/3")
    channel = SimpleNamespace(fetch_message=AsyncMock(return_value=message), send=AsyncMock())
    mod, obj = _giveaway_harness(monkeypatch, channel)

    asyncio.run(database.async_create_giveaway("1", "2", "3", "4", "Prize", 1, int(time.time()) - 1))
    asyncio.run(database.async_update_giveaway("3", participants_json='["10"]'))

    async def run():
        gw = await database.async_get_giveaway("3")
        await obj.roll_giveaway(gw)
        final = await database.async_get_giveaway("3")
        assert final["ended"] == 1
        assert final["announced_at"] > 0, "content error must be marked done to stop retry loop"
        assert await database.async_get_pending_giveaway_deliveries() == []
        # Running the loop again must not attempt delivery again.
        await obj.giveaway_loop.coro(obj)
        assert channel.fetch_message.await_count == 1
    asyncio.run(run())


# ─── MOD-8: /timeout validates range and reports applied duration ─────────────

class _ModRole:
    def __init__(self, position):
        self.position = position

    def __ge__(self, other):
        return self.position >= other.position


def _mod_interaction():
    sent = []

    async def send_message(*args, **kwargs):
        sent.append((args, kwargs))

    return SimpleNamespace(
        guild=SimpleNamespace(
            id=1, owner=SimpleNamespace(id=99),
            me=SimpleNamespace(top_role=_ModRole(100)),
        ),
        user=SimpleNamespace(id=99, top_role=_ModRole(100)),
        response=SimpleNamespace(send_message=AsyncMock(side_effect=send_message)),
        followup=SimpleNamespace(send=AsyncMock()),
    ), sent


def test_timeout_reports_applied_duration_and_rejects_out_of_range(monkeypatch):
    from cogs import moderation as mod

    monkeypatch.setattr(mod, "async_is_module_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(mod, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))

    async def run():
        cog = object.__new__(mod.Moderation)
        member = SimpleNamespace(
            top_role=_ModRole(1), mention="<@2>", timeout=AsyncMock()
        )
        interaction, sent = _mod_interaction()
        await mod.Moderation.timeout_cmd.callback(cog, interaction, member, "48h", "spam")
        assert member.timeout.await_count == 1
        delta = member.timeout.await_args.args[0]
        assert delta == timedelta(days=2)
        embed = interaction.response.send_message.await_args.kwargs["embed"]
        assert "2d" in embed.description
        assert "48h" not in embed.description

        member.timeout.reset_mock()
        interaction2, sent2 = _mod_interaction()
        await mod.Moderation.timeout_cmd.callback(cog, interaction2, member, "30d", "spam")
        assert member.timeout.await_count == 0
        args, kwargs = interaction2.response.send_message.await_args
        assert args[0] == mod.tr({"language": "en"}, "mod.invalid_duration")
        assert kwargs.get("ephemeral") is True
    asyncio.run(run())


def test_parse_duration_rejects_out_of_range_before_timedelta():
    from cogs import moderation as mod

    assert mod._parse_duration("48h") == timedelta(days=2)
    assert mod._parse_duration("30d") is None
    assert mod._parse_duration("700h") is None
    assert mod._parse_duration("0s") is None
    assert mod._parse_duration("28d") == timedelta(days=28)
    assert mod._format_duration(timedelta(hours=25)) == "1d 1h"
