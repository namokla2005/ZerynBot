"""F09/F10: offline master-toggle and durable TempVoice cleanup regressions."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import database as db
from cogs import verify as vf, tempvoice as tv


def interaction(guild, channel=None, uid=7):
    return NS(guild=guild, channel=channel,
              user=NS(id=uid, bot=False, roles=[], display_name="User", mention="<@7>",
                      voice=NS(channel=channel), guild_permissions=NS(administrator=False),
                      add_roles=AsyncMock(), remove_roles=AsyncMock()),
              response=NS(send_message=AsyncMock(), send_modal=AsyncMock(),
                          defer=AsyncMock(), edit_message=AsyncMock()),
              followup=NS(send=AsyncMock()))


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("entry", ["join", "button"])
def test_verify_master_toggle(temp_db, enabled, entry):
    async def run():
        db.set_module("1", "verify", enabled)
        db.upsert_verify_settings("1", enabled=1, hide_channels=1,
                                  pending_role_id="2", verified_role_id="3")
        roles = {n: NS(id=n, name=str(n)) for n in (2, 3)}
        guild = NS(id=1, name="Guild", get_role=roles.get)
        it = interaction(guild)
        if entry == "join":
            cog = vf.Verify(NS())
            it.user.guild = guild
            await cog.on_member_join(it.user)
        else:
            view = vf.VerifyView(NS())
            await view.children[0].callback(it)
            view.stop()
        assert it.user.add_roles.await_count == int(enabled)
    asyncio.run(run())


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("control", ["rename", "set_limit", "toggle_lock"])
def test_tempvoice_persistent_controls_master_toggle(temp_db, enabled, control):
    async def run():
        db.set_module("1", "tempvoice", enabled)
        db.update_tempvoice_settings("1", 1, "99", None)
        await db.async_add_active_temp_channel("8", "1", "7")
        guild = NS(id=1, default_role=NS(id=1), get_member=lambda n: None)
        ch = NS(id=8, guild=guild, set_permissions=AsyncMock(),
                overwrites_for=lambda role: NS(connect=None))
        it = interaction(guild, ch)
        view = tv.TempVoiceControlView()
        await getattr(view, control).callback(it)
        mutations = it.response.send_modal.await_count + ch.set_permissions.await_count
        assert mutations == int(enabled)
        view.stop()
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["rename", "limit"])
@pytest.mark.parametrize("stale", ["no", "master_off", "feature_off", "owner_changed", "untracked", "moved"])
def test_tempvoice_modal_revalidates_on_submit(temp_db, kind, stale):
    async def run():
        db.set_module("1", "tempvoice", True)
        db.update_tempvoice_settings("1", 1, "99", None)
        await db.async_add_active_temp_channel("8", "1", "7")
        guild = NS(id=1)
        ch = NS(id=8, guild=guild, edit=AsyncMock())
        it = interaction(guild, ch)
        modal = tv.RenameVoiceModal(ch, {}) if kind == "rename" else tv.LimitVoiceModal(ch, {})
        field = modal.new_name if kind == "rename" else modal.limit_input
        field._value = "12"
        if stale == "master_off":
            db.set_module("1", "tempvoice", False)
        elif stale == "feature_off":
            db.update_tempvoice_settings("1", 0, "99", None)
        elif stale == "owner_changed":
            await db.async_add_active_temp_channel("8", "1", "9")
        elif stale == "untracked":
            await db.async_remove_active_temp_channel("8")
        elif stale == "moved":
            it.user.voice.channel = NS(id=18, guild=guild)
            await db.async_add_active_temp_channel("18", "1", "7")
        await modal.on_submit(it)
        assert ch.edit.await_count == int(stale == "no")
        modal.stop()
    asyncio.run(run())


@pytest.mark.parametrize("master", [False, True])
@pytest.mark.parametrize("feature", [False, True])
@pytest.mark.parametrize("outcome", ["success", "failure", "not_found"])
def test_cleanup_preserves_tracking_until_confirmed_deleted(temp_db, master, feature, outcome):
    async def run():
        db.set_module("1", "tempvoice", master)
        db.update_tempvoice_settings("1", int(feature), "99", None)
        await db.async_add_active_temp_channel("8", "1", "7")
        tracked_during_delete = []
        async def delete(**kw):
            # The durable row must still exist while the REST operation is in flight.
            tracked_during_delete.append(bool(await db.async_get_active_temp_channel("8")))
            if outcome == "failure":
                raise RuntimeError("simulated deletion failure")
            if outcome == "not_found":
                import discord
                raise discord.NotFound(NS(status=404, reason="Not Found"), "gone")
        ch = NS(id=8, members=[], delete=AsyncMock(side_effect=delete))
        guild = NS(id=1)
        cog = tv.TempVoice(NS())
        member = NS(id=7, bot=False, guild=guild)
        await cog.on_voice_state_update(member, NS(channel=ch), NS(channel=None))
        assert ch.delete.await_count == 1
        assert tracked_during_delete == [True]
        assert bool(await db.async_get_active_temp_channel("8")) == (outcome == "failure")
    asyncio.run(run())


@pytest.mark.parametrize("resolution", ["cached", "missing", "not_found", "forbidden", "occupied"])
def test_cleanup_sweep_retries_durable_rows_after_restart(temp_db, resolution):
    async def run():
        import discord
        db.set_module("1", "tempvoice", False)
        await db.async_add_active_temp_channel("8", "1", "7")
        ch = NS(id=8, members=[object()] if resolution == "occupied" else [],
                delete=AsyncMock(side_effect=RuntimeError("transient")))
        fetch = AsyncMock(return_value=ch)
        if resolution == "not_found":
            fetch.side_effect = discord.NotFound(NS(status=404, reason="Not Found"), "gone")
        elif resolution == "forbidden":
            fetch.side_effect = discord.Forbidden(NS(status=403, reason="Forbidden"), "denied")
        guild = NS(id=1, get_channel=lambda n: ch if resolution in ("cached", "occupied") else None,
                   fetch_channel=fetch)
        cog = tv.TempVoice(NS(guilds=[guild]))
        await cog.cleanup_empty_channels()
        assert bool(await db.async_get_active_temp_channel("8")) == (resolution != "not_found")
        assert ch.delete.await_count == int(resolution in ("cached", "missing"))
        # A fresh cog has no retry memory: its next periodic pass still sees the row.
        if resolution in ("cached", "missing"):
            ch.delete.side_effect = None
            restarted = tv.TempVoice(NS(guilds=[guild]))
            await restarted.cleanup_empty_channels()
            assert ch.delete.await_count == 2
            assert await db.async_get_active_temp_channel("8") is None
    asyncio.run(run())


def test_cleanup_sweep_bounds_attempts_and_does_not_starve_rows(temp_db):
    async def run():
        channels = {}
        for cid in range(100, 130):
            await db.async_add_active_temp_channel(str(cid), "1", "7")
            channels[cid] = NS(id=cid, members=[], delete=AsyncMock(side_effect=RuntimeError("retry")))
        guild = NS(id=1, get_channel=channels.get)
        cog = tv.TempVoice(NS(guilds=[guild]))
        await cog.cleanup_empty_channels()
        assert sum(ch.delete.await_count for ch in channels.values()) == 25
        await cog.cleanup_empty_channels()
        assert sum(ch.delete.await_count for ch in channels.values()) == 50
        assert all(ch.delete.await_count >= 1 for ch in channels.values())
        assert len(db.get_active_temp_channels("1")) == 30
    asyncio.run(run())


def test_cleanup_loop_uses_cog_lifecycle():
    async def run():
        ready = asyncio.Event()
        async def wait_ready():
            await ready.wait()
        cog = tv.TempVoice(NS(wait_until_ready=wait_ready))
        await cog.cog_load()
        task = cog.cleanup_empty_channels.get_task()
        assert task is not None and not task.done()
        await asyncio.sleep(0)
        cog.cog_unload()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    asyncio.run(run())


@pytest.mark.parametrize("name,allowed", [("disable", True), ("enable", False), ("role", False)])
def test_verify_allows_only_cleanup_commands_when_master_disabled(temp_db, name, allowed):
    async def run():
        db.set_module("1", "verify", False)
        ctx = NS(guild=NS(id=1), command=NS(name=name), send=AsyncMock())
        assert await vf.Verify(NS()).cog_check(ctx) is allowed
    asyncio.run(run())


@pytest.mark.parametrize("master", [False, True])
@pytest.mark.parametrize("feature", [False, True])
def test_tempvoice_creation_requires_both_toggles(temp_db, master, feature):
    class HashableNS(NS):
        __hash__ = object.__hash__
    async def run():
        db.set_module("1", "tempvoice", master)
        db.update_tempvoice_settings("1", int(feature), "99", None)
        created = NS(id=8, name="Room", send=AsyncMock())
        guild = NS(id=1, default_role=1, create_voice_channel=AsyncMock(return_value=created))
        member = HashableNS(id=7, bot=False, guild=guild, display_name="User", name="User",
                            mention="<@7>", move_to=AsyncMock())
        cog = tv.TempVoice(NS())
        await cog.on_voice_state_update(member, NS(channel=None), NS(channel=NS(id=99, category=None)))
        expected = int(master and feature)
        assert guild.create_voice_channel.await_count == expected
        assert member.move_to.await_count == expected
        assert bool(await db.async_get_active_temp_channel("8")) == bool(expected)
    asyncio.run(run())


def test_cleanup_serializes_duplicate_events_and_keeps_occupied_channels(temp_db):
    async def run():
        await db.async_add_active_temp_channel("8", "1", "7")
        entered, release = asyncio.Event(), asyncio.Event()
        async def delete(**kw):
            entered.set()
            await release.wait()
        ch = NS(id=8, members=[], delete=AsyncMock(side_effect=delete))
        cog = tv.TempVoice(NS())
        first = asyncio.create_task(cog._delete_empty_channel(ch))
        await entered.wait()
        await cog._delete_empty_channel(ch)
        release.set()
        await first
        assert ch.delete.await_count == 1
        assert await db.async_get_active_temp_channel("8") is None
        await db.async_add_active_temp_channel("8", "1", "7")
        ch.members = [object()]
        await cog._delete_empty_channel(ch)
        assert ch.delete.await_count == 1
        assert await db.async_get_active_temp_channel("8")
    asyncio.run(run())


@pytest.mark.parametrize("control", ["rename", "set_limit", "toggle_lock"])
def test_old_panel_cannot_mutate_another_owned_channel(temp_db, control):
    async def run():
        db.set_module("1", "tempvoice", True)
        db.update_tempvoice_settings("1", 1, "99", None)
        guild = NS(id=1, default_role=NS(id=1), get_member=lambda n: None)
        original = NS(id=8, guild=guild)
        other = NS(id=18, guild=guild, set_permissions=AsyncMock(),
                   overwrites_for=lambda role: NS(connect=None))
        await db.async_add_active_temp_channel("8", "1", "7")
        await db.async_add_active_temp_channel("18", "1", "7")
        it = interaction(guild, original)
        it.user.voice.channel = other
        view = tv.TempVoiceControlView()
        await getattr(view, control).callback(it)
        assert other.set_permissions.await_count == 0
        assert it.response.send_modal.await_count == 0
        assert it.response.send_message.await_count == 1
        view.stop()
    asyncio.run(run())


@pytest.mark.parametrize("enabled", [False, True])
def test_tempvoice_slash_master_check(temp_db, enabled):
    async def run():
        db.set_module("1", "tempvoice", enabled)
        it = interaction(NS(id=1))
        assert await tv.TempVoice(NS()).interaction_check(it) is enabled
        assert it.response.send_message.await_count == int(not enabled)
    asyncio.run(run())
