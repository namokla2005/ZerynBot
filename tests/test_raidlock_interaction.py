"""Offline regression cho /automods raidlock & raidunlock (lỗi 10062).

Bug: hybrid subcommand làm nhiều write trên kênh (lockdown/unlock) rồi mới
`ctx.send(..., ephemeral=True)`. Với slash, `Context.send` chỉ dùng
followup nếu interaction đã được ACK; nếu chưa, nó gọi
`interaction.response.send_message` sau khi token đã hết hạn ->
10062 Unknown interaction (Discord chốt ACK sau 3 giây).

Test này không login Discord và không mở socket: fake interaction có clock
ảo, `send_message` đầu tiên sau 3s ném đúng lỗi 10062, còn defer phải xong
trước mọi I/O chậm. Prefix không defer (không có interaction) và vẫn gửi
bình thường như trước.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import automod as am

ACK_DEADLINE_SECONDS = 3.0


class VirtualClock:
    def __init__(self):
        self.now = 0.0


class FakeChannel:
    def __init__(self, channel_id, clock, events, slow_seconds=0.0):
        self.id = channel_id
        self.name = f"channel-{channel_id}"
        self._clock = clock
        self._events = events
        self.slow_seconds = slow_seconds
        self.last_overwrite = None

    def overwrites_for(self, _role):
        return discord.PermissionOverwrite()

    async def set_permissions(self, target, overwrite=None, reason=None):
        if self.slow_seconds:
            self._clock.now += self.slow_seconds
        self._events.append(("set_permissions", self._clock.now, self.id))
        self.last_overwrite = overwrite


class FakeGuild:
    def __init__(self, channels):
        self.id = 4242
        self.name = "Offline Guild"
        self.default_role = SimpleNamespace(id=999, mention="@everyone")
        self.text_channels = channels

    def get_channel(self, channel_id):
        return next((c for c in self.text_channels if c.id == channel_id), None)


class FakeInteractionResponse:
    """Giống discord.InteractionResponse: defer/initial response chỉ một lần,
    và initial response quá 3s bị từ chối đúng mã 10062."""

    def __init__(self, clock, events, messages):
        self._clock = clock
        self._events = events
        self._messages = messages
        self.acknowledged = False

    def is_done(self):
        return self.acknowledged

    def _ack(self, kind, **kwargs):
        if self.acknowledged:
            raise RuntimeError("Interaction already acknowledged")
        if self._clock.now >= ACK_DEADLINE_SECONDS:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"),
                {"code": 10062, "message": "Unknown interaction"},
            )
        self.acknowledged = True
        self._events.append((kind, self._clock.now, kwargs))

    async def defer(self, *, ephemeral=False, thinking=False):
        self._ack("defer", ephemeral=ephemeral, thinking=thinking)

    async def send_message(self, content=None, **kwargs):
        self._ack("initial_send", content=content, **kwargs)
        self._messages.append((content, {k: v for k, v in kwargs.items() if k != "content"}))

    async def followup_send(self, content=None, **kwargs):
        if not self.acknowledged:
            raise RuntimeError("Followup used before acknowledgement")
        self._events.append(("followup", self._clock.now, kwargs))
        self._messages.append((content, {k: v for k, v in kwargs.items() if k != "content"}))


class FakeContext:
    """Đúng nhánh của discord.py 2.7 Context.send: interaction chưa ACK ->
    response.send_message; đã defer -> followup; prefix -> gửi kênh thường."""

    def __init__(self, guild, interaction=None):
        self.guild = guild
        self.interaction = interaction
        self.prefix_messages = []

    async def send(self, content=None, **kwargs):
        if self.interaction is None:
            self.prefix_messages.append((content, kwargs))
            return None
        if self.interaction.response.is_done():
            return await self.interaction.followup.send(content=content, **kwargs)
        return await self.interaction.response.send_message(content=content, **kwargs)

    async def defer(self, *, ephemeral=False):
        """Trùng discord.py Context.defer: no-op prefix, defer interaction."""
        if self.interaction is None:
            return None
        await self.interaction.response.defer(ephemeral=ephemeral)


class Harness:
    def __init__(self, channel_ids, settings, *, slow=None, slow_settings=0.0, gs=None, prefix=False):
        self.clock = VirtualClock()
        self.events = []
        self.messages = []
        self.slow_settings = slow_settings
        slow = slow or {}
        channels = [
            FakeChannel(cid, self.clock, self.events, slow.get(cid, 0.0))
            for cid in channel_ids
        ]
        self.guild = FakeGuild(channels)
        response = FakeInteractionResponse(self.clock, self.events, self.messages)
        self.interaction = SimpleNamespace(
            response=response,
            followup=SimpleNamespace(send=response.followup_send),
            guild=self.guild,
            user=SimpleNamespace(id=1),
        )
        self.ctx = FakeContext(self.guild, None if prefix else self.interaction)
        self.settings = settings
        self.gs = gs or {"language": "vi"}
        self.update = AsyncMock()

    def install(self, monkeypatch):
        async def get_guild_settings(_guild_id):
            if self.slow_settings:
                self.clock.now += self.slow_settings
                self.events.append(("settings_read", self.clock.now, None))
            return self.gs

        async def get_automod_settings(_guild_id):
            return self.settings

        monkeypatch.setattr(am, "async_get_guild_settings", get_guild_settings)
        monkeypatch.setattr(am, "async_get_automod_settings", get_automod_settings)
        monkeypatch.setattr(am, "async_update_automod_settings", self.update)

    async def invoke(self, command_name):
        cog = am.Automod.__new__(am.Automod)
        cog.raid_locked_guilds = set()
        command = getattr(am.Automod, command_name)
        await command.callback(cog, self.ctx)


def _run(monkeypatch, harness, command_name):
    harness.install(monkeypatch)
    asyncio.run(harness.invoke(command_name))


def _events(harness):
    return [event[0] for event in harness.events]


def test_raidlock_slash_defers_before_slow_lockdown(monkeypatch):
    # 5 giây virtual trên kênh đầu: nếu không defer sớm, ACK đầu tiên sẽ
    # đến sau deadline và ném 10062.
    h = Harness([100, 200], {"raid_locked": 0, "raid_action": "lockdown"}, slow={100: 5.0})
    _run(monkeypatch, h, "raidlock")

    assert _events(h) == ["defer", "set_permissions", "set_permissions", "followup"]
    assert h.events[0][1] == 0.0 < ACK_DEADLINE_SECONDS < h.events[-1][1]
    assert h.events[0][2]["ephemeral"] is True
    assert h.events[3][2]["ephemeral"] is True
    assert h.messages == [
        (am.tr(h.gs, "automod.da_chuyen_server_sang_lockdown"), {"ephemeral": True}),
    ]
    assert h.update.await_args.kwargs["raid_locked"] == 1
    assert h.update.await_args.kwargs["raid_snapshot"]


def test_raidunlock_slash_defers_before_slow_unlock(monkeypatch):
    snapshot = json.dumps([{"channel_id": "100", "overwrite": {"send_messages": False}}])
    h = Harness(
        [100, 200],
        {"raid_locked": 1, "raid_snapshot": snapshot},
        slow={100: 5.0},
    )
    _run(monkeypatch, h, "raidunlock")

    assert _events(h) == ["defer", "set_permissions", "followup"]
    assert h.events[0][1] == 0.0 < ACK_DEADLINE_SECONDS < h.events[-1][1]
    assert h.events[0][2]["ephemeral"] is True
    assert h.events[2][2]["ephemeral"] is True
    assert h.messages == [
        (am.tr(h.gs, "automod.da_mo_khoa_server_khoi", restored=1), {"ephemeral": True}),
    ]
    assert h.update.await_args.kwargs["raid_locked"] == 0
    assert h.update.await_args.kwargs["raid_snapshot"] == "[]"


def test_raidlock_already_locked_slash_defers_before_reply(monkeypatch):
    h = Harness([100], {"raid_locked": 1, "raid_snapshot": "[]"})
    _run(monkeypatch, h, "raidlock")

    assert _events(h) == ["defer", "followup"]
    assert h.events[0][1] == 0.0
    assert h.events[0][2]["ephemeral"] is True
    assert h.events[1][2]["ephemeral"] is True
    assert h.messages == [
        (am.tr(h.gs, "automod.server_dang_o_trang_thai"), {"ephemeral": True}),
    ]
    assert h.update.await_count == 0


def test_raidlock_lockdown_failure_slash_defers_then_follows_up(monkeypatch):
    # Không kênh nào -> snapshot rỗng -> _start_lockdown trả False, vẫn phải
    # reply qua followup chứ không để interaction treo.
    h = Harness([], {"raid_locked": 0})
    _run(monkeypatch, h, "raidlock")

    assert _events(h) == ["defer", "followup"]
    assert h.messages == [
        (am.tr(h.gs, "common.error_occurred"), {"ephemeral": True}),
    ]


def test_raidlock_slash_defers_before_slow_settings_lookup(monkeypatch):
    # Đọc settings là await đầu tiên; defer phải trước nó, không chỉ trước
    # các lần set_permissions.
    h = Harness([100], {"raid_locked": 0}, slow_settings=4.0)
    _run(monkeypatch, h, "raidlock")

    assert _events(h) == ["defer", "settings_read", "set_permissions", "followup"]
    assert h.events[0][1] == 0.0 < ACK_DEADLINE_SECONDS < h.events[-1][1]
    assert h.messages == [
        (am.tr(h.gs, "automod.da_chuyen_server_sang_lockdown"), {"ephemeral": True}),
    ]


def test_raidlock_prefix_does_not_defer_and_still_sends(monkeypatch):
    h = Harness([100, 200], {"raid_locked": 0}, slow={100: 5.0}, prefix=True)
    _run(monkeypatch, h, "raidlock")

    # Prefix: không interaction nên không defer; vẫn gửi sau I/O chậm.
    assert "defer" not in _events(h)
    assert "initial_send" not in _events(h)
    assert h.ctx.prefix_messages == [
        (am.tr(h.gs, "automod.da_chuyen_server_sang_lockdown"), {"ephemeral": True}),
    ]
    assert h.update.await_args.kwargs["raid_locked"] == 1


@pytest.mark.parametrize("name", ["raidlock", "raidunlock"])
def test_raid_commands_keep_prefix_and_slash_checks(name):
    cmd = getattr(am.Automod, name)
    assert cmd.checks, f"{name} mất check đường prefix"
    app_cmd = cmd.app_command
    assert app_cmd is not None, f"{name} không có app command"
    assert app_cmd.checks, f"{name} mất check đường slash"