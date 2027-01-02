"""Regression: non-object JSON body must fail CSRF as 403, never raise 500."""
import asyncio
import json
from types import SimpleNamespace

import discord

from conftest import MOCK_GUILD_ID, MOCK_USER_ID, authed_client, login


def test_json_array_body_without_csrf_is_403(client):
    login(client)
    resp = client.post(
        f"/api/guild/{MOCK_GUILD_ID}/modules/music",
        data=json.dumps([1, 2]),
        content_type="application/json",
    )
    assert resp.status_code == 403


def test_stepup_non_ascii_password_returns_403_not_500(client, temp_db, monkeypatch):
    import config

    monkeypatch.setattr(config, "BOT_OWNER_ID", int(MOCK_USER_ID))
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "***")
    token = authed_client(client)
    resp = client.post(
        "/admin/system/stepup",
        json={"password": "sai mật khẩu"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 403


def test_automod_handles_already_deleted_message_and_still_warns(monkeypatch):
    import cogs.automod as automod

    class NotFoundLike(discord.NotFound):
        def __init__(self):
            self.status = 404
            self.code = 10008
            self.text = "Unknown Message"
            self.response = SimpleNamespace(status=404, reason="Not Found", headers={})
            Exception.__init__(self, "Unknown Message")

    class FakeMessage:
        def __init__(self):
            self.guild = SimpleNamespace(id=123, name="Guild", get_channel=lambda _id: None)
            self.author = SimpleNamespace(id=1, mention="<@1>", send=self._dm)
            self.content = "spam"
            self.jump_url = "https://discord.com/channels/1/2/3"
            self.channel = SimpleNamespace(mention="#general", send=self._send)
            self.sent = []
            self.dms = []

        async def _dm(self, **kwargs):
            self.dms.append(kwargs)

        async def _send(self, **kwargs):
            class Sent:
                async def delete(self, *a, **k):
                    return None

            self.sent.append(kwargs)
            return Sent()

        async def delete(self):
            raise NotFoundLike()

    calls = {"warn": 0}

    async def fake_settings(guild_id):
        return {}

    async def fake_add_warning(guild_id, user_id):
        calls["warn"] += 1
        return 1

    monkeypatch.setattr(automod, "async_get_guild_settings", fake_settings)
    monkeypatch.setattr(automod, "async_add_automod_warning", fake_add_warning)

    cog = object.__new__(automod.Automod)
    cog.bot = SimpleNamespace(dispatch=lambda *a, **k: None)
    msg = FakeMessage()

    asyncio.run(cog._handle_violation(msg, "spam", {}))

    assert calls["warn"] == 1
    assert msg.sent, "public warning was not sent after message.delete() failed"
