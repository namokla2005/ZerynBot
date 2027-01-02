"""Regression: channelinfo in thread, reminder length cap, summary truncation, early giveaway claim."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import database.events as events
from cogs import ai as ai_mod
from cogs import info as info_mod
from cogs import remind as remind_mod


def test_claim_giveaway_before_end_returns_none_then_claims_at_deadline(temp_db):
    async def scenario():
        await events.async_create_giveaway("1", "2", "3", "4", "Prize", 1, 1000)
        await events.async_update_giveaway("3", participants_json='["5"]')

        assert await events.async_claim_giveaway_delivery("3", now=999) is None

        claimed = await events.async_claim_giveaway_delivery("3", now=1000)
        assert claimed is not None
        assert claimed["winners_json"] == '["5"]'

    asyncio.run(scenario())


def test_channelinfo_in_thread_without_position(monkeypatch):
    monkeypatch.setattr(info_mod, "async_get_guild_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(info_mod, "embed_title", lambda *a, **k: a[-1] if a else "t")

    sent = []

    async def send(**kwargs):
        sent.append(kwargs)

    thread = SimpleNamespace(
        name="a-thread", id=55, type="public_thread",
        created_at=datetime.now(timezone.utc), category=None, parent=None,
    )
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=thread,
        author=SimpleNamespace(display_name="U", display_avatar=SimpleNamespace(url="x")),
        send=send,
    )
    cog = object.__new__(info_mod.Info)

    asyncio.run(info_mod.Info.channelinfo.callback(cog, ctx, None))

    embed = sent[0]["embed"]
    names = [f.name for f in embed.fields]
    assert info_mod.tr({}, "info.id_field") in names
    assert info_mod.tr({}, "info.vi_tri") not in names


def test_remindme_caps_long_reason(monkeypatch):
    monkeypatch.setattr(remind_mod, "async_get_guild_settings", AsyncMock(return_value={}))
    add = AsyncMock(return_value=7)
    monkeypatch.setattr(remind_mod, "async_add_reminder", add)
    monkeypatch.setattr(remind_mod, "embed_title", lambda *a, **k: a[-1] if a else "t")

    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=SimpleNamespace(id=2, mention="#general"),
        author=SimpleNamespace(id=3, display_name="U", display_avatar=SimpleNamespace(url="x")),
        send=AsyncMock(),
    )
    cog = object.__new__(remind_mod.Remind)

    asyncio.run(remind_mod.Remind.remindme.callback(cog, ctx, "1h", "x" * 2000, False))

    stored = add.await_args.kwargs["reason"]
    assert len(stored) == 500


def test_summarize_truncates_ai_output_to_embed_limit(monkeypatch):
    monkeypatch.setattr(ai_mod, "async_get_guild_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(ai_mod, "async_get_ai_settings", AsyncMock(return_value={"allow_summarize": 1}))
    monkeypatch.setattr(ai_mod, "async_get_global_setting", AsyncMock(return_value="m"))
    monkeypatch.setattr(ai_mod, "call_ai_api", AsyncMock(return_value="A" * 5000))
    monkeypatch.setattr(ai_mod, "embed_title", lambda *a, **k: a[-1] if a else "t")

    class FakeChannel:
        name = "chat"

        def history(self, limit):
            async def gen():
                yield SimpleNamespace(
                    id=1, content="hello", author=SimpleNamespace(bot=False, display_name="U")
                )

            return gen()

    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=1),
        channel=FakeChannel(),
        message=SimpleNamespace(id=999),
        author=SimpleNamespace(id=2, display_name="U", display_avatar=SimpleNamespace(url="x")),
        defer=AsyncMock(),
        send=AsyncMock(),
    )

    async def budget(*args, **kwargs):
        return None

    cog = object.__new__(ai_mod.AI)
    cog._consume_ai_budget = budget

    asyncio.run(ai_mod.AI.summarize.callback(cog, ctx, 30, None))

    embed = ctx.send.await_args.kwargs["embed"]
    assert len(embed.description) == 4096
