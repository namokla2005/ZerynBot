"""Regression: support routes honour session expiry/token; kick log uses its own toggle."""
import asyncio
import time
from types import SimpleNamespace

import config
import discord
from conftest import login


def _expire(client):
    with client.session_transaction() as sess:
        sess["auth_at"] = time.time() - (config.SESSION_LIFETIME_DAYS * 86400 + 3600)


def test_support_page_with_fresh_session_still_ok(client, temp_db):
    login(client)
    assert client.get("/support").status_code == 200


def test_support_page_expired_session_redirects_to_login(client, temp_db):
    login(client)
    _expire(client)
    resp = client.get("/support")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_support_api_expired_session_returns_401(client, temp_db):
    login(client)
    _expire(client)
    resp = client.get("/api/support/messages")
    assert resp.status_code == 401


def _run_member_remove(monkeypatch, kick_entry):
    from cogs import logger as lg

    class FakeGuild:
        id = 1
        me = SimpleNamespace(guild_permissions=SimpleNamespace(view_audit_log=True))

        def audit_logs(self, limit=None, action=None):
            entry = kick_entry

            async def gen():
                if entry is not None:
                    yield entry

            return gen()

    member = SimpleNamespace(id=42, guild=FakeGuild())

    cog = object.__new__(lg.Logger)
    seen = {}

    async def get_log_channel(guild, key):
        seen["key"] = key
        return None

    cog.get_log_channel = get_log_channel
    asyncio.run(lg.Logger.on_member_remove(cog, member))
    return seen.get("key")


def test_logger_kick_uses_kick_ban_toggle(monkeypatch):
    entry = SimpleNamespace(
        target=SimpleNamespace(id=42),
        user=SimpleNamespace(mention="<@9>"),
        reason="spam",
        created_at=discord.utils.utcnow(),
    )
    assert _run_member_remove(monkeypatch, entry) == "log_member_kick_ban"


def test_logger_leave_uses_join_leave_toggle(monkeypatch):
    assert _run_member_remove(monkeypatch, None) == "log_member_join_leave"
