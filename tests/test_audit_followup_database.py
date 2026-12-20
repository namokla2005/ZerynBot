"""Hồi quy các lỗi audit tầng database: COREX1-1/1-3/1-5, COREX2-2/2-5."""
import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import database as db
from database.community import CustomCommandLimitError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ─── COREX1-1: upsert_automod_settings không ghi đè cột không gửi ─────────────

def test_automod_upsert_only_writes_supplied_columns(temp_db):
    db.upsert_automod_settings("g1", spam_enabled=1, bad_words=["bad"], anti_raid_enabled=1)
    asyncio.run(db.async_update_automod_settings(
        "g1", raid_locked=1, raid_snapshot='[{"channel_id":"7"}]'
    ))
    # Dashboard ghi form cấu hình (không gửi raid_locked/raid_snapshot) khi guild
    # đang bị khóa: trạng thái khóa + snapshot của bot phải còn nguyên.
    db.upsert_automod_settings("g1", spam_enabled=0, links_enabled=1)
    settings = db.get_automod_settings("g1")
    assert settings["raid_locked"] == 1
    assert settings["raid_snapshot"] == [{"channel_id": "7"}]
    assert settings["spam_enabled"] == 0
    assert settings["links_enabled"] == 1
    # Cột cấu hình không gửi trong lần upsert thứ hai cũng không bị đổi.
    assert settings["bad_words"] == ["bad"]
    assert settings["anti_raid_enabled"] == 1

    # Sau khi bot mở khóa, một lần lưu form trễ từ dashboard không được khôi
    # phục lại trạng thái khóa đã bị xóa.
    asyncio.run(db.async_update_automod_settings("g1", raid_locked=0, raid_snapshot="[]"))
    db.upsert_automod_settings("g1", raid_action="ban")
    settings = db.get_automod_settings("g1")
    assert settings["raid_locked"] == 0
    assert settings["raid_snapshot"] == []
    assert settings["raid_action"] == "ban"

    # Nếu nơi gọi thực sự truyền raid_locked/raid_snapshot thì vẫn ghi được.
    db.upsert_automod_settings("g1", raid_locked=1, raid_snapshot=["s"])
    assert db.get_automod_settings("g1")["raid_snapshot"] == ["s"]


def test_automod_upsert_new_row_uses_defaults_for_omitted_columns(temp_db):
    db.upsert_automod_settings("g_new", bad_words=["x"])
    settings = db.get_automod_settings("g_new")
    assert settings["bad_words"] == ["x"]
    assert settings["raid_locked"] == 0
    assert settings["raid_snapshot"] == []
    assert settings["max_mentions"] == 5
    assert settings["nuke_actions"] == ["channel_delete", "role_delete", "guild_update"]


# ─── COREX1-3: giới hạn custom command nguyên tử ──────────────────────────────

def _seed_custom_commands(guild_id, count, creator="seed"):
    with db.get_db_connection() as conn:
        conn.executemany(
            "INSERT INTO custom_commands (guild_id, trigger, match_type, response_text, is_enabled, uses_count, creator_id) "
            "VALUES (?, ?, 'exact', 'r', 1, 0, ?)",
            [(guild_id, f"seed_{i}", f"{creator}_{i}") for i in range(count)],
        )
        conn.commit()


def test_custom_command_names_limits_sync_and_async(temp_db):
    for i in range(5):
        db.add_custom_command("g1", f"t{i}", "exact", "resp", creator_id="u1")
    with pytest.raises(CustomCommandLimitError) as exc:
        db.add_custom_command("g1", "t5", "exact", "resp", creator_id="u1")
    assert (exc.value.scope, exc.value.limit) == ("user", 5)

    with pytest.raises(CustomCommandLimitError) as exc:
        asyncio.run(db.async_add_custom_command("g1", "t5", "exact", "resp", creator_id="u1"))
    assert (exc.value.scope, exc.value.limit) == ("user", 5)
    assert asyncio.run(db.async_count_guild_custom_commands("g1")) == 5

    # Admin/nơi gọi được bỏ hạn mức cá nhân nhưng vẫn chịu hạn mức guild.
    db.add_custom_command("g1", "admin_t", "exact", "resp", creator_id="u1", enforce_user_limit=False)
    assert asyncio.run(db.async_count_guild_custom_commands("g1")) == 6

    # Chữ ký cũ (6 tham số vị trí) vẫn chạy và trả về rowid.
    rowid = db.add_custom_command("g1", "legacy", "exact", "resp", None, "u2")
    assert isinstance(rowid, int) and rowid > 0
    rowid2 = asyncio.run(db.async_add_custom_command("g1", "legacy2", "exact", "resp", None, "u3"))
    assert isinstance(rowid2, int) and rowid2 > rowid


def test_custom_command_guild_race_only_one_slot_wins(temp_db):
    _seed_custom_commands("g1", 49)

    async def race():
        async def add(trigger, creator):
            try:
                await db.async_add_custom_command("g1", trigger, "exact", "resp", creator_id=creator)
                return "ok"
            except CustomCommandLimitError as exc:
                return exc.scope

        return await asyncio.gather(add("a", "u_a"), add("b", "u_b"))

    results = asyncio.run(race())
    assert sorted(results) == ["guild", "ok"]
    assert asyncio.run(db.async_count_guild_custom_commands("g1")) == 50

    # Sync dùng cùng quy tắc: đủ 50 thì lượt kế tiếp bị chặn.
    with pytest.raises(CustomCommandLimitError) as exc:
        db.add_custom_command("g1", "c", "exact", "resp", creator_id="u_c")
    assert (exc.value.scope, exc.value.limit) == ("guild", 50)
    assert asyncio.run(db.async_count_guild_custom_commands("g1")) == 50


def test_customcommands_cog_reports_limit_error(temp_db, monkeypatch):
    from cogs import customcommands as cc

    for i in range(5):
        db.add_custom_command("99", f"u{i}", "exact", "resp", creator_id="22")

    class Response:
        def __init__(self):
            self.sent = []

        async def send_message(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=99, name="G"),
        user=SimpleNamespace(
            id=22,
            guild_permissions=SimpleNamespace(manage_guild=False, administrator=False),
        ),
        response=Response(),
    )
    monkeypatch.setattr(cc, "async_is_module_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(cc, "async_get_guild_settings", AsyncMock(return_value={"language": "vi"}))
    monkeypatch.setattr(cc, "tr", lambda s, key, **kw: f"{key}:{kw}")
    cog = object.__new__(cc.CustomCommands)
    asyncio.run(cc.CustomCommands.cmd_add.callback(cog, interaction, "new", "hello"))

    assert len(interaction.response.sent) == 1
    text = interaction.response.sent[0][0][0]
    assert "customcmd.user_limit_reached" in text
    assert asyncio.run(db.async_count_user_custom_commands("99", "22")) == 5


def test_customcommands_cog_admin_bypasses_user_limit(temp_db, monkeypatch):
    from cogs import customcommands as cc

    for i in range(5):
        db.add_custom_command("88", f"u{i}", "exact", "resp", creator_id="22")

    class Response:
        def __init__(self):
            self.sent = []

        async def send_message(self, *args, **kwargs):
            self.sent.append((args, kwargs))

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=88, name="G"),
        user=SimpleNamespace(
            id=22,
            guild_permissions=SimpleNamespace(manage_guild=True, administrator=True),
        ),
        response=Response(),
    )
    monkeypatch.setattr(cc, "async_is_module_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(cc, "async_get_guild_settings", AsyncMock(return_value={"language": "vi"}))
    monkeypatch.setattr(cc, "tr", lambda s, key, **kw: f"{key}:{kw}")
    cog = object.__new__(cc.CustomCommands)
    asyncio.run(cc.CustomCommands.cmd_add.callback(cog, interaction, "admin_new", "hello"))

    text = interaction.response.sent[0][0][0]
    assert "customcmd.added_success" in text
    assert asyncio.run(db.async_count_guild_custom_commands("88")) == 6


# ─── COREX1-5: /rank cho thành viên chưa có dữ liệu ───────────────────────────

def test_rank_missing_and_reset_member_not_first(temp_db):
    asyncio.run(db.async_add_user_xp("g1", "u1", 100, level_from_xp=lambda xp: xp // 10))
    assert asyncio.run(db.async_get_user_rank("g1", "u1")) == 1
    assert asyncio.run(db.async_get_user_level("g1", "new"))["xp"] == 0
    assert asyncio.run(db.async_get_user_rank("g1", "new")) == 2

    asyncio.run(db.async_add_user_xp("g1", "u2", 50, level_from_xp=lambda xp: xp // 10))
    assert asyncio.run(db.async_get_user_rank("g1", "u2")) == 2
    asyncio.run(db.async_reset_user_xp("g1", "u2"))
    assert asyncio.run(db.async_get_user_rank("g1", "u2")) == 2

    # Guild chỉ có XP 0 vẫn xếp hạng nhất.
    asyncio.run(db.async_reset_user_xp("g1", "u1"))
    assert asyncio.run(db.async_get_user_rank("g1", "new")) == 1


# ─── COREX2-2: lọc sinh nhật theo thành viên trước LIMIT ──────────────────────

def test_upcoming_birthdays_filters_members_before_limit(temp_db):
    rows = [(f"out_{i:03d}", 1, 6) for i in range(150)]
    rows += [(f"mem_{i:02d}", 15 + i, 6) for i in range(12)]
    with db.get_db_connection() as conn:
        conn.executemany(
            "INSERT INTO user_birthdays (user_id, day, month) VALUES (?, ?, ?)", rows
        )
        conn.commit()

    members = [f"mem_{i:02d}" for i in range(12)]
    result = asyncio.run(db.async_get_upcoming_birthdays(
        6, 1, limit=10, member_ids=members
    ))
    assert len(result) == 10
    assert [r["user_id"] for r in result] == [f"mem_{i:02d}" for i in range(10)]

    # Người thuộc guild xuất hiện dù có hơn 100 người ngoài gần hơn.
    result_two = asyncio.run(db.async_get_upcoming_birthdays(
        6, 1, limit=10, member_ids=["mem_11", "mem_00"]
    ))
    assert [r["user_id"] for r in result_two] == ["mem_00", "mem_11"]

    assert asyncio.run(db.async_get_upcoming_birthdays(6, 1, limit=10, member_ids=[])) == []

    # Không truyền member_ids: limit nhỏ vẫn tôn trọng LIMIT.
    unfiltered = asyncio.run(db.async_get_upcoming_birthdays(6, 1, limit=3))
    assert [r["user_id"] for r in unfiltered] == ["out_000", "out_001", "out_002"]

    # Đường cũ của /birthday list xin limit=100 rồi tự lọc: phải trả vượt quá
    # 100 để không mất thành viên guild khi có nhiều sinh nhật ngoài guild hơn.
    legacy_fetch = asyncio.run(db.async_get_upcoming_birthdays(6, 1, limit=100))
    ids = {r["user_id"] for r in legacy_fetch}
    assert len(legacy_fetch) > 100
    assert "mem_11" in ids


# ─── COREX2-5: timeout truyền vào không bị PRAGMA ghi đè ──────────────────────

def test_connect_timeout_honored_and_default_uses_constant(temp_db):
    from database.conn import _connect_sync, _connect_async, _DB_PRAGMA_SCRIPT

    with _connect_sync() as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == db.DB_BUSY_TIMEOUT_MS
    with _connect_sync(timeout=7.5) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 7500
    with _connect_sync(timeout=20) as conn:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 20000

    async def check_async():
        async with _connect_async() as conn:
            async with conn.execute("PRAGMA busy_timeout") as cur:
                assert (await cur.fetchone())[0] == db.DB_BUSY_TIMEOUT_MS
        async with _connect_async(timeout=3.5) as conn:
            async with conn.execute("PRAGMA busy_timeout") as cur:
                assert (await cur.fetchone())[0] == 3500

    asyncio.run(check_async())
    assert "busy_timeout" not in _DB_PRAGMA_SCRIPT.lower()


def test_tester_measures_default_app_busy_timeout(temp_db):
    import tester

    health = tester._db_health(temp_db)
    assert health.get("app_busy_timeout_ms") == db.DB_BUSY_TIMEOUT_MS
