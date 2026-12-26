# -*- coding: utf-8 -*-
"""Regression tests for audit follow-up AI/core fixes (CORE-2..7, COREX2-3, COREX2-4)."""
import asyncio
import json
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT, ROOT / "bot"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
_COGS = str(ROOT / "bot" / "cogs")
if _COGS not in sys.path:
    sys.path.insert(0, _COGS)
try:
    import ai as ai_cog  # noqa: E402
finally:
    if _COGS in sys.path:
        sys.path.remove(_COGS)

import ai_manager as aim  # noqa: E402
import database  # noqa: E402
from cache import cache  # noqa: E402


# ─── CORE-6: global setting cache + shared default model ───────────────────────

def test_global_setting_default_is_not_cached_when_missing_or_null(temp_db):
    cache.clear()
    assert database.get_global_setting("global_ai_model", "A") == "A"
    assert database.get_global_setting("global_ai_model", "B") == "B", \
        "default của nơi đọc sau bị đầu độc bởi default của nơi đọc đầu"

    with database._connect_sync() as conn:
        conn.execute("INSERT INTO bot_global_settings (key, value) VALUES ('null_setting', NULL)")
        conn.commit()
    cache.clear()
    assert database.get_global_setting("null_setting", "C") == "C"
    assert database.get_global_setting("null_setting", "D") == "D"

    database.set_global_setting("real_setting", "value")
    cache.clear()
    assert database.get_global_setting("real_setting", "fallback") == "value"


async def test_async_global_setting_does_not_cache_default(temp_db):
    cache.clear()
    assert await database.async_get_global_setting("global_ai_model", "X") == "X"
    assert await database.async_get_global_setting("global_ai_model", "Y") == "Y"


def test_shared_default_ai_model_is_gemini_flash(tmp_path):
    assert aim.DEFAULT_AI_MODEL == "gemini-3.6-flash"
    ai_src = (ROOT / "bot" / "cogs" / "ai.py").read_text(encoding="utf-8")
    admin_src = (ROOT / "dashboard" / "blueprints" / "admin.py").read_text(encoding="utf-8")
    mgr_src = (ROOT / "ai_manager.py").read_text(encoding="utf-8")
    assert "openai/gpt-oss-20b" not in ai_src
    assert "DEFAULT_AI_MODEL" in ai_src
    assert "DEFAULT_AI_MODEL" in admin_src
    assert 'DEFAULT_AI_MODEL = "gemini-3.6-flash"' in mgr_src


# ─── CORE-2: sliding 60s rate-limit timestamps per guild+member ────────────────

async def test_minute_limit_uses_per_call_timestamps(temp_db, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(ai_cog, "time", types.SimpleNamespace(
        monotonic=lambda: clock[0],
        strftime=time.strftime,
        gmtime=time.gmtime,
    ))
    monkeypatch.setattr(ai_cog, "AI_DAILY_USER_LIMIT", 0)
    monkeypatch.setattr(ai_cog, "AI_DAILY_GUILD_LIMIT", 0)
    with ai_cog._ai_rate_lock:
        ai_cog._ai_rate_events.clear()
    budget = {"rate_limit": 2}

    async def consume():
        return await ai_cog.AI._consume_ai_budget(None, "g_core2", "u_core2", budget)

    assert await consume() == ""            # t=0
    clock[0] = 50.0
    assert await consume() == ""            # t=50
    clock[0] = 70.0
    assert await consume() == "", "lượt t=0 đã hết 60s nên t=70 phải được phép"
    clock[0] = 71.0
    assert await consume() == "minute", "hai lượt t=50 và t=70 vẫn chiếm đủ hạn mức 2"


# ─── CORE-3: daily UTC quota persisted in SQLite, atomic, prunable ─────────────

def test_daily_budget_survives_restart_and_is_pruned(temp_db, monkeypatch):
    from database.ai import consume_ai_daily_budget
    day = "2026-12-20"
    gid, uid = "g_core3", "u_core3"

    assert consume_ai_daily_budget(day, gid, uid, 2, 5) is True
    assert consume_ai_daily_budget(day, gid, uid, 2, 5) is True
    assert consume_ai_daily_budget(day, gid, uid, 2, 5) is False, "chạm trần user"

    # Mô phỏng restart: state RAM sạch nhưng SQLite vẫn còn bộ đếm.
    ai_cog._ai_daily_user.clear()
    ai_cog._ai_daily_guild.clear()
    monkeypatch.setattr(ai_cog, "AI_DAILY_USER_LIMIT", 2)
    monkeypatch.setattr(ai_cog, "AI_DAILY_GUILD_LIMIT", 5)
    monkeypatch.setattr(ai_cog, "_ai_today", lambda: day)
    assert ai_cog._consume_daily_ai(gid, uid) is False

    with database._connect_sync() as conn:
        rows = {r[0]: r[1] for r in conn.execute(
            "SELECT scope, count FROM ai_daily_usage WHERE day=? AND guild_id=?", (day, gid)
        ).fetchall()}
    assert rows == {"user": 2, "guild": 2}, "bị từ chối thì không tăng bộ đếm nào"

    # Dữ liệu ngày cũ được dọn khi sang ngày mới / lần prune định kỳ.
    with database._connect_sync() as conn:
        conn.execute(
            "INSERT INTO ai_daily_usage (day, guild_id, scope, target_id, count) "
            "VALUES ('2020-01-01', ?, 'user', ?, 9)", (gid, uid)
        )
        conn.commit()
    import database.ai as db_ai
    monkeypatch.setattr(db_ai, "_ai_daily_last_prune_day", None)
    assert consume_ai_daily_budget("2026-12-21", gid, uid, 2, 5) is True
    with database._connect_sync() as conn:
        old = conn.execute("SELECT COUNT(*) FROM ai_daily_usage WHERE day='2020-01-01'").fetchone()[0]
    assert old == 0


# ─── CORE-4: /summarize keeps newest messages and reports selected count ───────

async def test_summarize_selects_newest_before_reversing(monkeypatch, temp_db):
    captured = {}

    async def fake_ai(prompt, *a, **kw):
        captured["prompt"] = prompt
        return "TÓM TẮT"

    async def fake_budget(self, *a, **kw):
        return ""

    async def fake_guild_settings(gid):
        return {"language": "vi"}

    async def fake_ai_settings(gid):
        return {"allow_summarize": 1, "rate_limit": 0}

    monkeypatch.setattr(ai_cog, "call_ai_api", fake_ai)
    monkeypatch.setattr(ai_cog.AI, "_consume_ai_budget", fake_budget)
    monkeypatch.setattr(ai_cog, "async_get_guild_settings", fake_guild_settings)
    monkeypatch.setattr(ai_cog, "async_get_ai_settings", fake_ai_settings)

    class Msg:
        def __init__(self, i):
            self.id = 100 + i
            self.author = SimpleNamespace(bot=False, display_name=f"U{i}")
            self.content = f"noi-dung-{i}"

    class Ctx:
        guild = SimpleNamespace(id=1)
        author = SimpleNamespace(id=2, display_name="Tester", display_avatar=SimpleNamespace(url="https://x/a.png"))
        message = SimpleNamespace(id=999)
        channel = SimpleNamespace(name="chat")

        def __init__(self):
            self.sent = []

        async def defer(self):
            pass

        async def send(self, *a, **kw):
            self.sent.append((a, kw))

    ctx = Ctx()

    def history(limit):
        async def gen():
            # Discord trả mới nhất -> cũ nhất; có 11 tin (N+1 với N=10).
            for i in range(10, -1, -1):
                yield Msg(i)
        return gen()

    ctx.channel.history = history
    cog = ai_cog.AI(bot=None)
    await ai_cog.AI.summarize.callback(cog, ctx, limit=10)

    prompt = captured["prompt"]
    assert "noi-dung-10" in prompt, "phải giữ tin MỚI nhất"
    assert "noi-dung-0" not in prompt, "tin cũ nhất phải bị loại khi chọn 10 tin"
    embed = ctx.sent[-1][1]["embed"]
    assert "10 tin" in embed.footer.text and "11 tin" not in embed.footer.text


# ─── CORE-5: actual model in result/log; prompt doesn't claim configured model ─

def test_sync_provider_returns_actual_model_and_logs_it(monkeypatch):
    mgr = aim.AIProviderManager()

    class Resp:
        status_code = 200
        def json(self):
            return {
                "model": "actual-fallback-model",
                "choices": [{"message": {"content": "xin chao"}}],
            }

    monkeypatch.setattr(aim.requests, "post", lambda *a, **k: Resp())
    monkeypatch.setattr(mgr, "load_pools", lambda: {
        "routing_mode": "groq", "model": "configured-model",
        "gemini_keys": [], "groq_keys": ["gsk_test_key"], "openrouter_keys": [],
    })
    monkeypatch.setattr(mgr, "_get_provider_chain", lambda routing, model: ["groq"])
    monkeypatch.setattr(mgr, "get_next_available_key", lambda provider, keys: keys[0])

    logged = []
    monkeypatch.setattr(aim, "ai_logger", SimpleNamespace(log_event=lambda **kw: logged.append(kw)))

    result = mgr.call_ai_sync("hi")
    ok, text = result
    assert ok is True and text == "xin chao"
    assert result[2] == "actual-fallback-model"
    assert aim.get_last_model_used() == "actual-fallback-model"
    ok_logs = [e for e in logged if e.get("status") == "OK"]
    assert ok_logs and ok_logs[-1]["model"] == "actual-fallback-model"


async def test_async_provider_result_carries_actual_model(monkeypatch):
    mgr = aim.AIProviderManager()
    monkeypatch.setattr(mgr, "load_pools", lambda: {
        "routing_mode": "groq", "model": "configured-model",
        "gemini_keys": [], "groq_keys": ["gsk_test_key"], "openrouter_keys": [],
    })
    monkeypatch.setattr(mgr, "_get_provider_chain", lambda routing, model: ["groq"])
    monkeypatch.setattr(mgr, "get_next_available_key", lambda provider, keys: keys[0])

    async def fake_groq(*a, **kw):
        return (True, "async reply", "async-actual-model")

    monkeypatch.setattr(mgr, "_call_groq_async", fake_groq)
    logged = []
    monkeypatch.setattr(aim, "ai_logger", SimpleNamespace(log_event=lambda **kw: logged.append(kw)))
    ok, text, used = await mgr.call_ai_async("hi")
    assert ok is True and text == "async reply" and used == "async-actual-model"
    assert [e for e in logged if e.get("status") == "OK"][-1]["model"] == "async-actual-model"


def test_system_prompt_does_not_claim_configured_model():
    cog = ai_cog.AI(bot=None)
    user = SimpleNamespace(id=123)
    prompt = cog._build_system_prompt(user, {"personality_preset": "friendly"})
    assert "THÔNG TIN MÔ HÌNH ĐANG CHẠY" not in prompt


def test_activity_feed_separates_configured_and_executed_model(client, temp_db, monkeypatch):
    from conftest import MOCK_USER_ID, login
    import config
    import database as db
    import ai_logger as al

    monkeypatch.setattr(config, "BOT_OWNER_ID", int(MOCK_USER_ID))
    monkeypatch.setattr(db, "get_global_setting", lambda key, default="": {
        "global_ai_model": "configured-model",
        "global_ai_provider": "groq",
    }.get(key, default))
    snapshot = {
        "ok": True, "max_id": 1,
        "models": {
            "model1": {"model": "actual-model", "provider": "openrouter"},
            "model2": {"model": "critic"},
        },
        "logs": [],
    }
    monkeypatch.setattr(al.ai_logger, "get_snapshot", lambda since_id=0: snapshot)
    login(client, user_id=MOCK_USER_ID)
    resp = client.get("/api/admin/ai/activity-feed")
    assert resp.status_code == 200
    m1 = resp.get_json()["models"]["model1"]
    assert m1["model"] == "actual-model", "không được ghi đè model thực bằng model cấu hình"
    assert m1["provider"] == "openrouter"
    assert m1["configured_model"] == "configured-model"
    assert m1["configured_provider"] == "groq"


# ─── COREX2-3: dev guild sync failure doesn't block global --sync ──────────────

async def test_dev_guild_sync_error_does_not_block_global_sync(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("zeryn_bot_entry", ROOT / "bot" / "bot.py")
    bot_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bot_mod)
    import config

    calls = {"global": 0, "stored": []}

    class FakeTree:
        interaction_check = None
        on_error = None
        def get_commands(self):
            return []
        def copy_global_to(self, guild=None):
            pass
        async def sync(self, guild=None):
            if guild is not None:
                raise RuntimeError("bot left dev guild")
            calls["global"] += 1
            return []

    class FakeBot(bot_mod.BotV2):
        def __init__(self):
            self.__dict__["_fake_tree"] = FakeTree()
            self.last_used = {}

        @property
        def tree(self):
            return self._fake_tree

        def add_check(self, fn):
            return None

        async def _write_health(self, *a, **k):
            return None

        async def _offline_watchdog_task(self):
            return None

        async def _get_stored_sync_fingerprint(self):
            return ""

        async def _store_sync_fingerprint(self, fp):
            calls["stored"].append(fp)

    bot = FakeBot()

    monkeypatch.setattr(bot_mod, "BotV2", bot_mod.BotV2, raising=False)
    monkeypatch.setattr(config, "DEV_GUILD_ID", 123456)
    monkeypatch.setattr(bot_mod.os, "listdir", lambda path: [])
    monkeypatch.setattr(sys, "argv", ["main.py", "--sync"])

    await bot.setup_hook()

    assert calls["global"] == 1, "lỗi sync dev guild không được chặn sync toàn cục"
    assert len(calls["stored"]) == 1, "chỉ lưu fingerprint sau khi sync toàn cục thành công"

    # Global sync lỗi -> không được lưu fingerprint.
    calls["global"] = 0
    calls["stored"].clear()
    async def fail_global(guild=None):
        if guild is not None:
            raise RuntimeError("dev down")
        raise RuntimeError("discord down")
    bot.tree.sync = fail_global
    await bot.setup_hook()
    assert calls["stored"] == []


def _async_return(value):
    async def inner():
        return value
    return inner()


# ─── COREX2-4: async unload waits in-flight batch and flushes only uncommitted ─

async def test_stats_unload_waits_inflight_and_does_not_rewrite_committed(monkeypatch):
    from cogs import stats

    started = asyncio.Event()
    release = asyncio.Event()
    writes = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        return None

    monkeypatch.setattr(stats, "asyncio", types.SimpleNamespace(
        sleep=fake_sleep,
        CancelledError=asyncio.CancelledError,
        Event=asyncio.Event,
        create_task=asyncio.create_task,
    ))

    async def increment(gid, stype, skey, count):
        writes.append((gid, stype, skey, count))
        if len(writes) == 1:
            started.set()
            await release.wait()

    monkeypatch.setattr(stats, "async_increment_stat", increment)

    async def ready():
        pass

    bot = SimpleNamespace(wait_until_ready=ready, is_closed=lambda: False)
    cog = stats.Stats(bot)
    await real_sleep(0)
    cog._stat_buffer = {
        ("g", "message", "total"): 2,
        ("g", "channel_message", "c1"): 3,
        ("g", "member", "join"): 1,
    }
    cog._stats_pending.set()
    await asyncio.wait_for(started.wait(), 1)

    # Sự kiện mới đến giữa lúc mẻ cũ đang ghi.
    cog._stat_buffer[("g", "member", "leave")] = 5
    unload_task = asyncio.create_task(cog.cog_unload())
    await real_sleep(0)
    assert not unload_task.done(), "unload phải chờ mẻ đang ghi hoàn tất"

    release.set()
    await asyncio.wait_for(unload_task, 1)

    keys = [(s[0], s[1], s[2]) for s in writes]
    assert len(keys) == 4, f"mỗi khóa chỉ ghi đúng một lần: {writes}"
    assert set(keys) == {
        ("g", "message", "total"),
        ("g", "channel_message", "c1"),
        ("g", "member", "join"),
        ("g", "member", "leave"),
    }
    assert cog._stat_buffer == {}


# ─── CORE-7: /help registry has optional command string argument ───────────────

def test_help_registry_declares_optional_command_argument():
    import commands_data
    cmd = commands_data.get_command_data("help")
    assert cmd["usage"] == "/help [command]"
    assert cmd["example"] == "/help command:play"
    args = cmd["args"]
    assert len(args) == 1
    arg = args[0]
    assert arg["name"] == "command"
    assert arg["type"] == "String"
    assert arg["required"] is False
    assert arg["desc"]
