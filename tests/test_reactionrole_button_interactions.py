"""Offline button routing: no config, dotenv, database connections or gateway."""
import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock

import discord
import pytest


@pytest.fixture
def rig(monkeypatch):
    database = ModuleType("database")
    database.async_get_guild_settings = AsyncMock(return_value={"language": "en"})
    database.async_is_module_enabled = AsyncMock(return_value=True)
    database.async_get_reaction_role_button = AsyncMock(return_value="9")
    translations = ModuleType("i18n")
    translations.tr = lambda settings, key, **kw: key + (":" + kw["role"] if kw else "")
    with monkeypatch.context() as imports:
        imports.setitem(sys.modules, "database", database)
        imports.setitem(sys.modules, "i18n", translations)
        spec = importlib.util.spec_from_file_location(
            "rr_buttons_under_test", Path(__file__).parents[1] / "bot/cogs/reactionroles.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    role = NS(id=9, name="Member", mention="<@&9>", managed=False, tags=None,
              permissions=discord.Permissions.none(), position=2, is_default=lambda: False)
    class Top:
        def __le__(self, other):
            return 10 <= other.position
    member = NS(id=4, bot=False, roles=[], add_roles=AsyncMock(), remove_roles=AsyncMock())
    guild = NS(id=1, get_role=lambda rid: role if rid == 9 else None,
               fetch_member=AsyncMock(return_value=member),
               me=NS(guild_permissions=discord.Permissions(manage_roles=True), top_role=Top()))
    events = []
    async def defer(**kwargs):
        assert kwargs == {"ephemeral": True, "thinking": True}
        events.append("ack")
    async def binding(*args):
        assert events and events[0] == "ack"
        events.append("binding")
        return "9"
    database.async_get_reaction_role_button.side_effect = binding
    async def settings(guild_id):
        assert events and events[0] == "ack"
        assert guild_id == str(guild.id)
        return {"language": "en"}
    async def enabled(guild_id, module_name):
        assert events and events[0] == "ack"
        assert (guild_id, module_name) == (str(guild.id), "reactionroles")
        return database.async_is_module_enabled.return_value
    async def fetch(user_id):
        assert events and events[0] == "ack"
        assert database.async_get_reaction_role_button.await_count >= 1
        return member
    async def mutation(*args, **kwargs):
        assert events and events[0] == "ack"
        assert database.async_get_reaction_role_button.await_count >= 1
    async def followup(*args, **kwargs):
        assert events and events[0] == "ack"
        assert kwargs == {"ephemeral": True}
    database.async_get_guild_settings.side_effect = settings
    database.async_is_module_enabled.side_effect = enabled
    guild.fetch_member.side_effect = fetch
    member.add_roles.side_effect = mutation
    member.remove_roles.side_effect = mutation
    interaction = NS(type=discord.InteractionType.component,
                     data={"custom_id": "rr:2:3", "component_type": 2},
                     guild=guild, guild_id=1, channel_id=5, message=NS(id=6),
                     user=NS(id=4, bot=False), response=NS(defer=AsyncMock(side_effect=defer)),
                     followup=NS(send=AsyncMock(side_effect=followup)))
    return NS(module=module, db=database, cog=module.ReactionRoles(NS()),
              role=role, member=member, guild=guild, interaction=interaction, events=events)


@pytest.mark.parametrize("change", [
    {"data": None}, {"data": {}},
    *[{"data": {"custom_id": value, "component_type": 2}} for value in (
        "rr:2:3:4", "xrr:2:3", "rr:2:3\n", "rr:-2:3", "rr:2:٣", "rr:0:3",
        "rr:02:3", "rr:" + "2" * 21 + ":3", "rr:2:", None, 23)],
    {"data": {"custom_id": "rr:2:3", "component_type": 3}},
    {"type": discord.InteractionType.application_command},
    {"guild": None}, {"user": NS(id=4, bot=True)}, {"message": None},
])
def test_unrelated_or_invalid_interactions_are_ignored(rig, change):
    for key, value in change.items():
        setattr(rig.interaction, key, value)
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.interaction.response.defer.assert_not_awaited()
    rig.db.async_get_guild_settings.assert_not_awaited()
    rig.member.add_roles.assert_not_awaited()


@pytest.mark.parametrize("failure, expected", [
    ("disabled", "disabled"), ("wrongscope", "unavailable"),
    ("stale_message", "unavailable"), ("deleted", "unavailable"),
    ("default", "unavailable"), ("managed", "unavailable"),
    ("integration", "unavailable"), ("bot_tag", "unavailable"),
    ("missing_bot", "forbidden"), ("permission", "forbidden"),
    ("hierarchy", "forbidden"), ("fetched_bot", "unavailable"),
])
def test_rejects_unavailable_or_unassignable_roles(rig, failure, expected):
    if failure == "disabled":
        rig.db.async_is_module_enabled.return_value = False
    elif failure in ("wrongscope", "stale_message"):
        rig.db.async_get_reaction_role_button.side_effect = None
        rig.db.async_get_reaction_role_button.return_value = None
    elif failure == "deleted":
        rig.guild.get_role = lambda rid: None
    elif failure == "default":
        rig.role.is_default = lambda: True
    elif failure == "managed":
        rig.role.managed = True
    elif failure in ("integration", "bot_tag"):
        rig.role.tags = NS(integration_id=77 if failure == "integration" else None,
                           bot_id=88 if failure == "bot_tag" else None)
    elif failure == "missing_bot":
        rig.guild.me = None
    elif failure == "permission":
        rig.guild.me.guild_permissions.manage_roles = False
    elif failure == "hierarchy":
        rig.role.position = 10
    elif failure == "fetched_bot":
        rig.member.bot = True
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.member.add_roles.assert_not_awaited()
    rig.member.remove_roles.assert_not_awaited()
    rig.interaction.followup.send.assert_awaited_once_with(
        f"reactionroles.button_{expected}", ephemeral=True)


DANGEROUS_PERMISSIONS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_webhooks",
    "kick_members", "ban_members", "moderate_members", "manage_messages", "manage_threads",
    "manage_nicknames", "mute_members", "deafen_members", "move_members", "mention_everyone",
    "manage_events", "manage_expressions", "view_audit_log",
)


@pytest.mark.parametrize("permission", DANGEROUS_PERMISSIONS)
def test_rejects_explicit_dangerous_permission_bits(rig, permission):
    setattr(rig.role.permissions, permission, True)
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.member.add_roles.assert_not_awaited()
    rig.guild.fetch_member.assert_not_awaited()
    rig.interaction.followup.send.assert_awaited_once_with(
        "reactionroles.button_unavailable", ephemeral=True)


def http_error(kind):
    status = {discord.Forbidden: 403, discord.NotFound: 404}.get(kind, 500)
    return kind(NS(status=status, reason="offline"), "offline failure")


@pytest.mark.parametrize("kind", [discord.NotFound, discord.Forbidden, discord.HTTPException])
def test_ack_failure_never_executes_or_sends_a_followup(rig, kind):
    rig.interaction.response.defer.side_effect = http_error(kind)
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.db.async_get_guild_settings.assert_not_awaited()
    rig.member.add_roles.assert_not_awaited()
    rig.interaction.followup.send.assert_not_awaited()


@pytest.mark.parametrize("seam, failure, expected", [
    ("settings", RuntimeError("db offline"), "error"),
    ("enabled", RuntimeError("db offline"), "error"),
    ("binding", RuntimeError("db offline"), "error"),
    ("fetch", http_error(discord.Forbidden), "forbidden"),
    ("fetch", http_error(discord.NotFound), "unavailable"),
    ("add", http_error(discord.HTTPException), "error"),
    ("add", http_error(discord.Forbidden), "forbidden"),
    ("add", http_error(discord.NotFound), "unavailable"),
])
def test_failures_are_localized_without_retry(rig, seam, failure, expected):
    target = {"settings": rig.db.async_get_guild_settings,
              "enabled": rig.db.async_is_module_enabled,
              "binding": rig.db.async_get_reaction_role_button,
              "fetch": rig.guild.fetch_member, "add": rig.member.add_roles}[seam]
    target.side_effect = failure
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.interaction.followup.send.assert_awaited_once_with(
        f"reactionroles.button_{expected}", ephemeral=True)
    assert rig.member.add_roles.await_count <= 1
    assert not rig.cog._button_inflight


@pytest.mark.parametrize("kind", [discord.Forbidden, discord.NotFound, discord.HTTPException])
def test_followup_failure_never_repeats_successful_mutation(rig, kind):
    rig.interaction.followup.send.side_effect = http_error(kind)
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.member.add_roles.assert_awaited_once()
    assert rig.interaction.followup.send.await_count == 1
    assert not rig.cog._button_inflight


def test_crosspanel_same_user_role_is_busy_then_recovers(rig):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def fetch(uid):
            entered.set()
            await release.wait()
            return rig.member
        rig.guild.fetch_member.side_effect = fetch
        rig.db.async_get_reaction_role_button.side_effect = None
        first = asyncio.create_task(rig.cog.on_interaction(rig.interaction))
        await entered.wait()
        other = NS(**vars(rig.interaction))
        other.data = {"custom_id": "rr:7:8", "component_type": 2}
        other.followup = NS(send=AsyncMock())
        await asyncio.wait_for(rig.cog.on_interaction(other), timeout=0.2)
        other.followup.send.assert_awaited_once_with("reactionroles.button_busy", ephemeral=True)
        assert rig.guild.fetch_member.await_count == 1
        release.set()
        await first
        assert not rig.cog._button_inflight
        await rig.cog.on_interaction(other)
        assert rig.member.add_roles.await_count == 2
    asyncio.run(run())


def test_global_capacity_rejects_without_queuing(rig):
    rig.cog._button_inflight = {(1, uid, 9) for uid in range(100, 164)}
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.guild.fetch_member.assert_not_awaited()
    rig.interaction.followup.send.assert_awaited_once_with("reactionroles.button_busy", ephemeral=True)
    assert len(rig.cog._button_inflight) == 64


def test_timeout_bounds_slow_work_and_cleans_up(rig, monkeypatch):
    real_timeout = asyncio.timeout
    durations = []
    def short_timeout(seconds):
        durations.append(seconds)
        return real_timeout(0.01)
    monkeypatch.setattr(rig.module.asyncio, "timeout", short_timeout)
    async def fetch(uid):
        await asyncio.sleep(1)
    rig.guild.fetch_member.side_effect = fetch
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    assert durations == [20]
    assert not rig.cog._button_inflight
    rig.member.add_roles.assert_not_awaited()
    rig.interaction.followup.send.assert_awaited_once_with("reactionroles.button_error", ephemeral=True)


def test_cancellation_releases_role_lock(rig):
    async def run():
        entered = asyncio.Event()
        async def fetch(uid):
            entered.set()
            await asyncio.Event().wait()
        rig.guild.fetch_member.side_effect = fetch
        task = asyncio.create_task(rig.cog.on_interaction(rig.interaction))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not rig.cog._button_inflight
    asyncio.run(run())


@pytest.mark.parametrize("has_role", [False, True])
def test_database_row_contract_survives_fresh_cog_without_views(rig, has_role):
    rig.db.async_get_reaction_role_button.side_effect = None
    rig.db.async_get_reaction_role_button.return_value = {"role_id": "9", "panel_id": 2}
    rig.member.roles = [rig.role] if has_role else []
    # Reconstructing the cog has no dashboard publication or view-registration state.
    restarted = rig.module.ReactionRoles(NS())
    assert ("on_interaction", "on_interaction") in restarted.__cog_listeners__
    asyncio.run(restarted.on_interaction(rig.interaction))
    action = rig.member.remove_roles if has_role else rig.member.add_roles
    action.assert_awaited_once()


@pytest.mark.parametrize("field", ["guild", "channel", "message", "panel", "item"])
def test_current_interaction_scope_is_bound_exactly(rig, field):
    expected = ("2", "3", "1", "5", "6")
    async def exact_binding(*scope):
        assert rig.events == ["ack"]
        return "9" if scope == expected else None
    rig.db.async_get_reaction_role_button.side_effect = exact_binding
    if field == "guild":
        rig.guild.id = 99
    elif field == "channel":
        rig.interaction.channel_id = 99
    elif field == "message":
        rig.interaction.message.id = 99
    elif field == "panel":
        rig.interaction.data["custom_id"] = "rr:99:3"
    else:
        rig.interaction.data["custom_id"] = "rr:2:99"
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.member.add_roles.assert_not_awaited()
    rig.interaction.followup.send.assert_awaited_once_with(
        "reactionroles.button_unavailable", ephemeral=True)


@pytest.mark.parametrize("has_role", [False, True])
def test_toggle_uses_live_member_and_acks_before_database(rig, has_role):
    rig.member.roles = [rig.role] if has_role else []
    asyncio.run(rig.cog.on_interaction(rig.interaction))
    rig.db.async_get_reaction_role_button.assert_awaited_once_with("2", "3", "1", "5", "6")
    rig.guild.fetch_member.assert_awaited_once_with(4)
    action = rig.member.remove_roles if has_role else rig.member.add_roles
    action.assert_awaited_once()
    key = "button_removed" if has_role else "button_added"
    rig.interaction.followup.send.assert_awaited_once_with(
        f"reactionroles.{key}:<@&9>", ephemeral=True)
