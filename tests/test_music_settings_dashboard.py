"""Hồi quy: migration cột cài đặt nhạc + default settings + route dashboard."""
import asyncio
import sqlite3

import pytest

pytest.importorskip("flask", reason="Dashboard tests cần flask")
pytest.importorskip("flask_limiter", reason="Dashboard tests cần flask-limiter")

from conftest import MOCK_GUILD_ID, MOCK_USER_ID, login, set_csrf_token  # noqa: E402

NEW_COLUMNS = (
    "music_mode_247",
    "music_inactivity_timeout",
    "music_loop_mode",
    "music_autoplay",
    "music_shuffle",
)


def test_init_db_migrates_legacy_guilds_table_twice_without_data_loss(tmp_path):
    import database
    from database.guilds import _guild_columns

    old_path = database.get_db_path()
    db_file = tmp_path / "legacy.db"
    try:
        with sqlite3.connect(db_file) as conn:
            conn.execute(
                """CREATE TABLE guilds (
                    guild_id TEXT PRIMARY KEY,
                    language TEXT DEFAULT 'vi',
                    welcome_message TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            conn.execute(
                "INSERT INTO guilds (guild_id, language, welcome_message) "
                "VALUES ('42', 'en', 'hello')"
            )
            conn.commit()
        database.set_db_path(str(db_file))

        # Cache cột có thể được nạp trước migration (DB cũ).
        assert "music_mode_247" not in _guild_columns()

        database.init_db()
        database.init_db()

        with sqlite3.connect(db_file) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(guilds)")}
            row = conn.execute(
                "SELECT language, welcome_message, music_mode_247, "
                "music_inactivity_timeout, music_loop_mode, music_autoplay, "
                "music_shuffle FROM guilds WHERE guild_id = '42'"
            ).fetchone()

        for name in NEW_COLUMNS:
            assert name in cols, f"thiếu cột {name} sau migration"
        assert row == ("en", "hello", 0, 180, 0, 0, 0), "mất dữ liệu hoặc sai default"
        assert "music_mode_247" in _guild_columns(), "cache cột guilds bị stale sau init_db"

        database.upsert_guild(
            "42",
            music_mode_247=1,
            music_inactivity_timeout=120,
            music_loop_mode=2,
            music_autoplay=1,
            music_shuffle=1,
        )
        settings = database.get_guild_settings("42")
        assert settings["welcome_message"] == "hello"
        assert settings["language"] == "en"
        assert settings["music_mode_247"] == 1
        assert settings["music_inactivity_timeout"] == 120
        assert settings["music_loop_mode"] == 2
        assert settings["music_autoplay"] == 1
        assert settings["music_shuffle"] == 1
    finally:
        database.set_db_path(old_path)


def test_default_settings_include_music_keys(temp_db):
    import database

    settings = database.get_guild_settings("no-such-guild")
    assert settings["music_mode_247"] == 0
    assert settings["music_inactivity_timeout"] == 180
    assert settings["music_loop_mode"] == 0
    assert settings["music_autoplay"] == 0
    assert settings["music_shuffle"] == 0

    async_settings = asyncio.run(database.async_get_guild_settings("no-such-guild-async"))
    for key in NEW_COLUMNS:
        assert key in async_settings
    assert async_settings["music_inactivity_timeout"] == 180


def test_music_page_renders_settings_card(client, temp_db):
    import database

    login(client, guild_id=MOCK_GUILD_ID)
    database.upsert_guild(MOCK_GUILD_ID, music_mode_247=1, music_inactivity_timeout=600)
    resp = client.get(f"/dashboard/{MOCK_GUILD_ID}/music")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert f"/dashboard/{MOCK_GUILD_ID}/music/settings" in html
    assert 'name="music_mode_247"' in html
    assert 'name="music_inactivity_minutes"' in html
    assert 'min="1"' in html and 'max="60"' in html
    assert 'value="10"' in html
    assert "music.settings_title" not in html


def test_save_music_settings_saves_checkbox_and_minutes(client, temp_db):
    import database

    login(client, guild_id=MOCK_GUILD_ID)
    token = set_csrf_token(client)
    resp = client.post(
        f"/dashboard/{MOCK_GUILD_ID}/music/settings",
        data={"music_mode_247": "1", "music_inactivity_minutes": "12"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 302
    assert f"/dashboard/{MOCK_GUILD_ID}/music" in resp.headers["Location"]
    settings = database.get_guild_settings(MOCK_GUILD_ID)
    assert settings["music_mode_247"] == 1
    assert settings["music_inactivity_timeout"] == 720

    # Tắt checkbox 24/7 + kẹp dưới (0 -> 1 phút).
    resp = client.post(
        f"/dashboard/{MOCK_GUILD_ID}/music/settings",
        data={"music_inactivity_minutes": "0"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 302
    settings = database.get_guild_settings(MOCK_GUILD_ID)
    assert settings["music_mode_247"] == 0
    assert settings["music_inactivity_timeout"] == 60

    # Kẹp trên (999 -> 60 phút).
    client.post(
        f"/dashboard/{MOCK_GUILD_ID}/music/settings",
        data={"music_mode_247": "1", "music_inactivity_minutes": "999"},
        headers={"X-CSRF-Token": token},
    )
    settings = database.get_guild_settings(MOCK_GUILD_ID)
    assert settings["music_mode_247"] == 1
    assert settings["music_inactivity_timeout"] == 3600

    # Rỗng / không hợp lệ -> mặc định 3 phút.
    client.post(
        f"/dashboard/{MOCK_GUILD_ID}/music/settings",
        data={"music_inactivity_minutes": "abc"},
        headers={"X-CSRF-Token": token},
    )
    settings = database.get_guild_settings(MOCK_GUILD_ID)
    assert settings["music_mode_247"] == 0
    assert settings["music_inactivity_timeout"] == 180


def test_save_music_settings_requires_guild_access(client, temp_db):
    import database

    token = set_csrf_token(client)
    resp = client.post(
        f"/dashboard/{MOCK_GUILD_ID}/music/settings",
        data={"music_mode_247": "1", "music_inactivity_minutes": "5"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]
    assert database.get_guild_settings(MOCK_GUILD_ID)["music_mode_247"] == 0

    # Đã đăng nhập nhưng guild không nằm trong danh sách có quyền.
    login(client, user_id=MOCK_USER_ID, guild_id="1110000000000000009")
    token = set_csrf_token(client)
    resp = client.post(
        f"/dashboard/{MOCK_GUILD_ID}/music/settings",
        data={"music_mode_247": "1", "music_inactivity_minutes": "5"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 302
    assert "/login" not in resp.headers["Location"]
    assert database.get_guild_settings(MOCK_GUILD_ID)["music_mode_247"] == 0

    # GET trang cũng bị chặn quyền như các route dashboard khác.
    resp = client.get(f"/dashboard/{MOCK_GUILD_ID}/music")
    assert resp.status_code == 302
