"""Regression: verify defaults keep guild_id, automod update upserts, moderation permission checks."""
import asyncio
from types import SimpleNamespace

import database as db
from cogs import moderation


def _settings_patches(monkeypatch, settings):
    async def module_enabled(guild_id, module):
        return True

    async def guild_settings(guild_id):
        return settings

    monkeypatch.setattr(moderation, "async_is_module_enabled", module_enabled)
    monkeypatch.setattr(moderation, "async_get_guild_settings", guild_settings)


class Interaction:
    def __init__(self, actor_role=5, bot_role=10, owner=None):
        self.messages = []
        user = SimpleNamespace(id=1, top_role=actor_role)
        self.user = user
        self.guild = SimpleNamespace(
            id=1,
            owner=owner if owner else object(),
            me=SimpleNamespace(top_role=bot_role),
        )
        self.response = SimpleNamespace(send_message=self._send)

    async def _send(self, content=None, **kwargs):
        self.messages.append((content, kwargs))


def _cog():
    return moderation.Moderation.__new__(moderation.Moderation)


def test_get_verify_settings_default_keeps_guild_id(temp_db):
    assert db.get_verify_settings("g123")["guild_id"] == "g123"


def test_async_get_verify_settings_default_keeps_guild_id(temp_db):
    assert asyncio.run(db.async_get_verify_settings("g456"))["guild_id"] == "g456"


def test_async_update_automod_settings_inserts_missing_row(temp_db):
    async def scenario():
        await db.async_update_automod_settings("g9", raid_locked=1)
        settings = await db.async_get_automod_settings("g9")
        assert settings["raid_locked"] == 1

    asyncio.run(scenario())


def _member(top_role, timeout_calls):
    async def timeout(delta, reason=None):
        timeout_calls.append((delta, reason))

    return SimpleNamespace(top_role=top_role, mention="<@22>", id=22, timeout=timeout)


def test_untimeout_blocks_higher_role_member(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction(actor_role=5, bot_role=10)
    calls = []
    member = _member(6, calls)

    asyncio.run(moderation.Moderation.untimeout_cmd.callback(_cog(), inter, member))

    assert calls == []
    assert inter.messages[0][0] == moderation.tr({"language": "en"}, "mod.cannot_target_higher")


def test_untimeout_blocks_when_bot_role_too_low(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction(actor_role=20, bot_role=5)
    calls = []
    member = _member(10, calls)

    asyncio.run(moderation.Moderation.untimeout_cmd.callback(_cog(), inter, member))

    assert calls == []
    assert inter.messages[0][0] == moderation.tr({"language": "en"}, "mod.bot_role_too_low")


def test_untimeout_allows_normal_member(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction(actor_role=5, bot_role=10)
    calls = []
    member = _member(2, calls)

    asyncio.run(moderation.Moderation.untimeout_cmd.callback(_cog(), inter, member))

    assert len(calls) == 1 and calls[0][0] is None


def _target(manage: bool):
    t = SimpleNamespace(
        mention="#target",
        edits=[],
        permissions_for=lambda user: SimpleNamespace(manage_channels=manage),
    )

    async def edit(**kwargs):
        t.edits.append(kwargs)

    async def set_permissions(role, overwrite=None):
        t.edits.append({"overwrite": overwrite})

    t.edit = edit
    t.set_permissions = set_permissions
    t.overwrites_for = lambda role: SimpleNamespace(send_messages=True)
    return t


def test_slowmode_requires_permission_on_target_channel(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction()
    target = _target(manage=False)

    asyncio.run(moderation.Moderation.slowmode.callback(_cog(), inter, 5, target))

    assert target.edits == []
    assert inter.messages[0][0] == moderation.tr({"language": "en"}, "common.no_permission")


def test_slowmode_edits_when_user_manages_target(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction()
    target = _target(manage=True)

    asyncio.run(moderation.Moderation.slowmode.callback(_cog(), inter, 5, target))

    assert target.edits == [{"slowmode_delay": 5}]


def test_lock_requires_permission_on_target_channel(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction()
    target = _target(manage=False)

    asyncio.run(moderation.Moderation.lock.callback(_cog(), inter, target))

    assert target.edits == []
    assert inter.messages[0][0] == moderation.tr({"language": "en"}, "common.no_permission")


def test_unlock_requires_permission_on_target_channel(monkeypatch):
    _settings_patches(monkeypatch, {"language": "en"})
    inter = Interaction()
    target = _target(manage=False)

    asyncio.run(moderation.Moderation.unlock.callback(_cog(), inter, target))

    assert target.edits == []
    assert inter.messages[0][0] == moderation.tr({"language": "en"}, "common.no_permission")
