"""Exercise the real /ban callback offline against Discord's ACK deadline.

Virtual time makes slow DB/DM/ban requests deterministic without sleeping for
seconds. The response fake rejects late first responses with Discord error 10062
and rejects a second initial response, rather than accepting every send blindly.
"""
import asyncio
from types import SimpleNamespace

import discord
import pytest

from cogs import moderation


class InteractionHarness:
    def __init__(self, *, enabled=True, target_role=2, bot_role=10,
                 slow_step: str | None = "module_db", dm_closed=False, owner=False):
        self.now = 0
        self.acknowledged = False
        self.events = []
        self.messages = []
        self.enabled = enabled
        self.slow_step = slow_step
        self.dm_closed = dm_closed
        self.settings = {"language": "en"}
        user = SimpleNamespace(id=11, top_role=5)
        self.interaction = SimpleNamespace(
            user=user,
            guild=SimpleNamespace(
                id=1, name="Offline guild", owner=user if owner else object(),
                me=SimpleNamespace(top_role=bot_role),
            ),
            response=SimpleNamespace(
                defer=self.defer, is_done=lambda: self.acknowledged,
                send_message=self.initial_send,
            ),
            followup=SimpleNamespace(send=self.followup_send),
        )
        self.member = SimpleNamespace(
            id=22, mention="<@22>", top_role=target_role,
            send=self.dm, ban=self.ban,
        )

    def acknowledge(self):
        if self.acknowledged:
            raise RuntimeError("Interaction already acknowledged")
        if self.now >= 3:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"),
                {"code": 10062, "message": "Unknown interaction"},
            )
        self.acknowledged = True

    async def defer(self, **kwargs):
        self.acknowledge()
        self.events.append(("defer", self.now, kwargs))

    async def initial_send(self, content=None, **kwargs):
        self.acknowledge()
        self.events.append(("initial_send", self.now, kwargs))
        self.messages.append((content, kwargs))

    async def followup_send(self, content=None, **kwargs):
        if not self.acknowledged:
            raise RuntimeError("Followup before acknowledgement")
        self.events.append(("followup", self.now, kwargs))
        self.messages.append((content, kwargs))

    async def io(self, name, payload=None):
        # Record state before the await; DM exceptions are intentionally swallowed
        # by production code, so assert these records outside the callback instead.
        self.events.append((name, self.now, self.acknowledged, payload))
        if name == self.slow_step:
            self.now += 4
        await asyncio.sleep(0)

    async def module_enabled(self, guild_id, module):
        await self.io("module_db", (guild_id, module))
        return self.enabled

    async def guild_settings(self, guild_id):
        await self.io("settings_db", guild_id)
        return self.settings

    async def dm(self, content):
        await self.io("dm", content)
        if self.dm_closed:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"),
                {"code": 50007, "message": "Cannot send messages to this user"},
            )

    async def ban(self, **kwargs):
        await self.io("ban", kwargs)

    def run(self, monkeypatch, **kwargs):
        monkeypatch.setattr(moderation, "async_is_module_enabled", self.module_enabled)
        monkeypatch.setattr(moderation, "async_get_guild_settings", self.guild_settings)
        cog = moderation.Moderation.__new__(moderation.Moderation)
        asyncio.run(moderation.Moderation.ban.callback(
            cog, self.interaction, self.member, **kwargs,
        ))

    def assert_deferred(self):
        assert self.events[0] == ("defer", 0, {"thinking": True})
        assert [event[0] for event in self.events].count("defer") == 1
        assert "initial_send" not in [event[0] for event in self.events]
        assert all(event[2] is True for event in self.events
                   if event[0] in {"module_db", "settings_db", "dm", "ban"})
        assert len(self.messages) == 1
        assert self.events[-1][0] == "followup"


@pytest.mark.parametrize("slow_step", ["module_db", "settings_db", "dm", "ban"])
def test_ban_survives_slow_io_after_immediate_ack(monkeypatch, slow_step):
    h = InteractionHarness(slow_step=slow_step)
    h.run(monkeypatch, reason="offline regression", delete_days=2)
    h.assert_deferred()
    assert h.now == 4
    assert [event[0] for event in h.events] == [
        "defer", "module_db", "settings_db", "dm", "ban", "followup",
    ]
    assert h.events[1][3] == ("1", "moderation")
    assert h.events[2][3] == "1"
    assert h.events[4][3] == {
        "reason": f"{h.interaction.user}: offline regression", "delete_message_days": 2,
    }
    content, kwargs = h.messages[0]
    assert content is None
    assert isinstance(kwargs["embed"], discord.Embed)
    assert moderation.tr(h.settings, "mod.ban_success", user=h.member.mention,
                         reason="offline regression") in kwargs["embed"].description


def test_ban_still_bans_when_slow_dm_is_forbidden(monkeypatch):
    h = InteractionHarness(slow_step="dm", dm_closed=True)
    h.run(monkeypatch)
    h.assert_deferred()
    assert [event[0] for event in h.events] == [
        "defer", "module_db", "settings_db", "dm", "ban", "followup",
    ]
    assert h.events[4][3]["delete_message_days"] == 0
    assert moderation.tr(h.settings, "mod.no_reason") in h.events[4][3]["reason"]
    assert "embed" in h.messages[0][1]


@pytest.mark.parametrize("options,key", [
    ({"enabled": False}, "common.module_disabled"),
    ({"target_role": 5}, "mod.cannot_target_higher"),
    ({"target_role": 6}, "mod.cannot_target_higher"),
    ({"bot_role": 2}, "mod.bot_role_too_low"),
    ({"bot_role": 1}, "mod.bot_role_too_low"),
])
def test_ban_rejections_follow_up_without_dm_or_ban(monkeypatch, options, key):
    h = InteractionHarness(**options)
    h.run(monkeypatch)
    h.assert_deferred()
    assert [event[0] for event in h.events] == [
        "defer", "module_db", "settings_db", "followup",
    ]
    assert h.now == 4
    args = {"module": "Moderation"} if key == "common.module_disabled" else {}
    assert h.messages == [(moderation.tr(h.settings, key, **args), {"ephemeral": True})]


def test_ban_owner_bypasses_actor_hierarchy_but_still_completes(monkeypatch):
    h = InteractionHarness(owner=True, target_role=6)
    h.run(monkeypatch)
    h.assert_deferred()
    assert [event[0] for event in h.events].count("ban") == 1
    assert "embed" in h.messages[0][1]


def test_disabled_module_still_uses_initial_response_for_undeferred_commands(monkeypatch):
    h = InteractionHarness(enabled=False, slow_step=None)
    monkeypatch.setattr(moderation, "async_is_module_enabled", h.module_enabled)
    monkeypatch.setattr(moderation, "async_get_guild_settings", h.guild_settings)
    cog = moderation.Moderation.__new__(moderation.Moderation)
    assert asyncio.run(cog._check_module(h.interaction)) is None
    assert [event[0] for event in h.events] == ["module_db", "settings_db", "initial_send"]
    assert h.messages == [(
        moderation.tr(h.settings, "common.module_disabled", module="Moderation"),
        {"ephemeral": True},
    )]
