"""Real /warn callback, virtual Discord ACK deadline, entirely offline."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import discord
import pytest

from cogs import moderation


class WarnHarness:
    def __init__(self, *, slow_step="module_db", total=1, enabled=True,
                 target_bot=False, target_role=2, bot_role=10, dm_closed=False):
        self.now = 0
        self.acknowledged = False
        self.pending_original = False
        self.deferred_ephemeral = False
        self.visibility = []
        self.events = []
        self.messages = []
        self.slow_step = slow_step
        self.total = total
        self.enabled = enabled
        self.dm_closed = dm_closed
        self.settings = {"language": "en"}
        self.interaction = SimpleNamespace(
            user=SimpleNamespace(id=11, top_role=5),
            guild=SimpleNamespace(id=1, name="Offline guild", owner=object(),
                                  me=SimpleNamespace(top_role=bot_role)),
            response=SimpleNamespace(defer=self.defer, send_message=self.initial_send,
                                     is_done=lambda: self.acknowledged),
            followup=SimpleNamespace(send=self.followup),
            edit_original_response=self.edit_original,
        )
        self.member = SimpleNamespace(id=22, mention="<@22>", bot=target_bot,
                                      top_role=target_role, send=self.dm,
                                      timeout=self.timeout, kick=self.kick)

    def acknowledge(self):
        if self.acknowledged:
            raise RuntimeError("Duplicate initial response")
        if self.now >= 3:
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"),
                {"code": 10062, "message": "Unknown interaction"},
            )
        self.acknowledged = True

    async def defer(self, **kwargs):
        self.acknowledge()
        self.pending_original = True
        self.deferred_ephemeral = kwargs.get("ephemeral", False)
        self.events.append(("defer", self.now, kwargs))

    async def edit_original(self, **kwargs):
        assert self.acknowledged and self.pending_original
        self.pending_original = False
        self.events.append(("edit_original", self.now, kwargs))

    async def initial_send(self, content=None, **kwargs):
        self.acknowledge()
        self.events.append(("initial_send", self.now, kwargs))
        self.messages.append((content, kwargs))

    async def followup(self, content=None, **kwargs):
        if not self.acknowledged:
            raise RuntimeError("Followup before ACK")
        # The first followup fulfilling a deferred original inherits its flags.
        ephemeral = (self.deferred_ephemeral if self.pending_original
                     else kwargs.get("ephemeral", False))
        self.pending_original = False
        self.visibility.append(ephemeral)
        self.events.append(("followup", self.now, kwargs))
        self.messages.append((content, kwargs))

    async def io(self, step, payload=None):
        # Assertions outside swallowed DM exception blocks verify ACK ordering.
        self.events.append((step, self.now, self.acknowledged, payload))
        if step == self.slow_step:
            self.now += 4
        await asyncio.sleep(0)

    async def module_enabled(self, guild_id, module):
        await self.io("module_db", (guild_id, module))
        return self.enabled

    async def guild_settings(self, guild_id):
        await self.io("settings_db", guild_id)
        return self.settings

    async def add_warning(self, *args):
        await self.io("warning_write", args)
        return 77

    async def count_warnings(self, *args):
        await self.io("warning_count", args)
        return self.total

    async def dm(self, content):
        await self.io("dm", content)
        if self.dm_closed:
            raise discord.Forbidden(
                SimpleNamespace(status=403, reason="Forbidden"),
                {"code": 50007, "message": "Cannot send messages to this user"},
            )

    async def timeout(self, duration, **kwargs):
        await self.io("timeout", (duration, kwargs))

    async def kick(self, **kwargs):
        await self.io("kick", kwargs)

    def run(self, monkeypatch):
        for name, fake in {
            "async_is_module_enabled": self.module_enabled,
            "async_get_guild_settings": self.guild_settings,
            "async_add_mod_warning": self.add_warning,
            "async_count_mod_warnings": self.count_warnings,
        }.items():
            monkeypatch.setattr(moderation, name, fake)
        cog = moderation.Moderation.__new__(moderation.Moderation)
        asyncio.run(moderation.Moderation.warn.callback(
            cog, self.interaction, self.member, "offline regression",
        ))

    def assert_deferred(self):
        assert self.events[0] == ("defer", 0, {"thinking": True, "ephemeral": True})
        names = [event[0] for event in self.events]
        assert names.count("defer") == 1
        assert "initial_send" not in names
        assert all(event[2] is True for event in self.events
                   if event[0] not in {"defer", "followup", "edit_original"})
        assert names[-1] == "followup"
        assert len(self.messages) == 1


@pytest.mark.parametrize("slow_step,total,action", [
    ("module_db", 1, None),
    ("settings_db", 1, None),
    ("warning_write", 1, None),
    ("warning_count", 1, None),
    ("dm", 1, None),
    ("timeout", 3, "timeout"),
    ("kick", 5, "kick"),
])
def test_warn_ack_precedes_each_slow_io(monkeypatch, slow_step, total, action):
    h = WarnHarness(slow_step=slow_step, total=total)
    h.run(monkeypatch)
    h.assert_deferred()
    assert h.now == 4
    assert [event[0] for event in h.events] == [
        "defer", "module_db", "settings_db", "warning_write", "warning_count",
        *([action] if action else []), "dm", "edit_original", "followup",
    ]
    assert h.events[1][3] == ("1", "moderation")
    assert h.events[2][3] == "1"
    assert h.events[3][3] == ("1", "22", "11", "offline regression")
    assert h.events[4][3] == ("1", "22")
    if action == "timeout":
        assert h.events[5][3] == (
            timedelta(hours=1), {"reason": "Auto-timeout: 3 warnings"},
        )
    elif action == "kick":
        assert h.events[5][3] == {"reason": "Auto-kick: 5 warnings"}
    assert h.events[-3][3] == moderation.tr(
        h.settings, "mod.warn_dm", server="Offline guild",
        reason="offline regression", total=total,
    )
    content, kwargs = h.messages[0]
    assert content is None
    assert h.visibility == [False]
    assert kwargs["ephemeral"] is False
    assert h.events[-2][2] == {"content": moderation.tr(h.settings, "common.success")}
    embed = kwargs["embed"]
    assert isinstance(embed, discord.Embed)
    assert moderation.tr(
        h.settings, "mod.warn_success", user="<@22>",
        reason="offline regression", warn_id=77, total=total,
    ) in embed.description
    assert len(embed.fields) == (1 if action else 0)
    if action:
        assert embed.fields[0].value == moderation.tr(
            h.settings, "mod.auto_" + action, total=total,
        )


@pytest.mark.parametrize("options,key", [
    ({"target_bot": True}, "mod.cannot_warn_bot"),
    ({"target_role": 5}, "mod.cannot_target_higher"),
    ({"bot_role": 2}, "mod.bot_role_too_low"),
    ({"enabled": False}, "common.module_disabled"),
])
def test_warn_denials_after_slow_db_have_no_mutations(monkeypatch, options, key):
    h = WarnHarness(**options)
    h.run(monkeypatch)
    h.assert_deferred()
    assert h.now == 4
    assert [event[0] for event in h.events] == [
        "defer", "module_db", "settings_db", "followup",
    ]
    params = {"module": "Moderation"} if key == "common.module_disabled" else {}
    assert h.messages == [(moderation.tr(h.settings, key, **params), {"ephemeral": True})]
    assert h.visibility == [True]


def test_warn_closed_slow_dm_still_returns_warning_embed(monkeypatch):
    h = WarnHarness(slow_step="dm", dm_closed=True)
    h.run(monkeypatch)
    h.assert_deferred()
    assert h.now == 4
    assert [event[0] for event in h.events] == [
        "defer", "module_db", "settings_db", "warning_write", "warning_count",
        "dm", "edit_original", "followup",
    ]
    assert isinstance(h.messages[0][1]["embed"], discord.Embed)


def test_expired_initial_defer_prevents_any_warning_or_member_action(monkeypatch):
    h = WarnHarness()
    h.now = 4
    with pytest.raises(discord.NotFound) as exc:
        h.run(monkeypatch)
    assert exc.value.code == 10062
    assert h.events == []
    assert h.messages == []


@pytest.mark.parametrize("total,action", [(3, "timeout"), (5, "kick")])
def test_forbidden_escalation_still_confirms_warning_without_false_action(monkeypatch,total,action):
    h = WarnHarness(total=total, slow_step=action)
    async def forbidden(*args, **kwargs):
        await h.io(action)
        raise discord.Forbidden(SimpleNamespace(status=403,reason="Forbidden"),
                                {"code":50013,"message":"Missing Permissions"})
    setattr(h.member,action,forbidden)
    h.run(monkeypatch)
    h.assert_deferred()
    assert [x[0] for x in h.events].count("warning_write") == 1
    assert [x[0] for x in h.events].count(action) == 1
    assert h.messages[0][1]["embed"].fields == []
    assert h.visibility == [False]
