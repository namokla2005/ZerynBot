"""Hồi quy cho các lỗi audit WEB-1, MOD-5, MOD-6, MOD-7, WEB-8.

- WEB-1: xóa phòng TempVoice trên dashboard chỉ gỡ theo dõi sau khi Discord xác nhận
  đã xóa (hoặc phòng đã mất); lỗi thì giữ bản ghi để thử lại.
- MOD-5: tạo ticket mà gửi bảng đóng lỗi -> bấm lại hoàn tất bảng trên đúng kênh cũ,
  không tạo kênh mới và chỉ dispatch "open" một lần.
- MOD-6: đóng ticket chỉ dispatch "close" sau khi xóa kênh thành công; lỗi báo riêng
  và giải phóng khóa; hai người bấm cùng lúc không xóa hai lần.
- MOD-7: TempVoice tạo phòng xong nhưng ghi DB lỗi -> đối chiếu lại, thu hồi phòng
  còn trống, giữ ID để vòng quét sau dọn nếu chưa xác nhận được.
- WEB-8: tổng tiền lưu thông tính toàn bộ tài khoản của guild, không cap top 1000.
"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import discord

import database as db
from cogs import tempvoice as tv
from cogs import ticket as ticket_cog


class H(NS):
    """SimpleNamespace hashable để dùng làm key PermissionOverwrite targets."""
    __hash__ = object.__hash__


# ─── WEB-1 · Dashboard xóa TempVoice phải chờ Discord xác nhận ────────────────

@pytest.fixture()
def flask_ready():
    pytest.importorskip("flask")
    pytest.importorskip("flask_limiter")


def _seed_active(channel_id="555", guild_id="999999999999999999"):
    asyncio.run(db.async_add_active_temp_channel(str(channel_id), str(guild_id), "7"))


def _tracked(channel_id="555", guild_id="999999999999999999"):
    return any(str(r["channel_id"]) == str(channel_id)
               for r in db.get_active_temp_channels(str(guild_id)))


@pytest.mark.parametrize(
    "status,removed",
    [(204, True), (200, True), (404, True), (500, False), (403, False)],
)
def test_web1_dashboard_delete_keeps_tracking_until_discord_confirms(
    flask_ready, client, temp_db, monkeypatch, status, removed
):
    from conftest import authed_client, MOCK_GUILD_ID
    import dashboard.blueprints.guild as guild_bp

    _seed_active("555", MOCK_GUILD_ID)
    resp_mock = Mock(status_code=status)
    delete_mock = Mock(return_value=resp_mock)
    monkeypatch.setattr(guild_bp.requests, "delete", delete_mock)

    token = authed_client(client)
    resp = client.post(
        f"/dashboard/{MOCK_GUILD_ID}/tempvoice/delete_channel/555",
        headers={"X-CSRF-Token": token},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)
    assert delete_mock.call_count == 1
    assert delete_mock.call_args.args[0].endswith("/channels/555")
    assert _tracked("555", MOCK_GUILD_ID) is (not removed)


def test_web1_dashboard_delete_network_error_keeps_row(
    flask_ready, client, temp_db, monkeypatch
):
    from conftest import authed_client, MOCK_GUILD_ID
    import dashboard.blueprints.guild as guild_bp

    _seed_active("555", MOCK_GUILD_ID)
    monkeypatch.setattr(
        guild_bp.requests, "delete", Mock(side_effect=RuntimeError("network down"))
    )
    token = authed_client(client)
    resp = client.post(
        f"/dashboard/{MOCK_GUILD_ID}/tempvoice/delete_channel/555",
        headers={"X-CSRF-Token": token},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 303)
    assert _tracked("555", MOCK_GUILD_ID)


def test_web1_dashboard_cannot_delete_untracked_or_foreign_channel(
    flask_ready, client, temp_db, monkeypatch
):
    from conftest import authed_client, MOCK_GUILD_ID
    import dashboard.blueprints.guild as guild_bp

    _seed_active("777", "other-guild")
    delete_mock = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(guild_bp.requests, "delete", delete_mock)
    token = authed_client(client)
    client.post(
        f"/dashboard/{MOCK_GUILD_ID}/tempvoice/delete_channel/777",
        headers={"X-CSRF-Token": token},
        follow_redirects=False,
    )
    assert delete_mock.call_count == 0
    assert _tracked("777", "other-guild")
    assert not _tracked("777", MOCK_GUILD_ID)


# ─── Helpers cho ticket cog ───────────────────────────────────────────────────

def _ticket_env(monkeypatch, btn_id=3):
    category = Mock(spec=discord.CategoryChannel)
    category.id = 10
    category.channels = []
    channels = {10: category}

    channel = NS(
        id=555,
        name="ticket-alice-support",
        mention="<#555>",
        topic="Ticket: alice (ID: 7) | Support",
        send=AsyncMock(),
        delete=AsyncMock(),
    )
    guild = NS(
        id=1,
        default_role=H(id=0),
        me=H(id=99),
        get_channel=lambda cid: channels.get(cid),
        get_role=lambda rid: None,
        get_member=lambda mid: None,
        create_text_channel=AsyncMock(return_value=channel),
    )
    channels[555] = channel
    guild.create_text_channel.side_effect = lambda **kw: (
        category.channels.append(channel) if channel not in category.channels else None,
        channel,
    )[1]
    monkeypatch.setattr(ticket_cog.db, "async_get_guild_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(ticket_cog.db, "async_is_module_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(
        ticket_cog.db,
        "async_get_ticket_button",
        AsyncMock(return_value={
            "id": btn_id,
            "label": "Support",
            "category_id": "10",
            "support_role_id": None,
        }),
    )
    return guild, category, channel


def _component(guild, custom_id, channel=None, member=None):
    member = member or H(
        id=7, name="Alice", mention="<@7>", display_name="Alice", bot=False, guild=guild,
        guild_permissions=NS(administrator=True, manage_channels=True),
    )
    inter = NS(
        type=discord.InteractionType.component,
        data={"custom_id": custom_id},
        guild=guild,
        channel=channel,
        user=member,
    )
    inter.response = NS(defer=AsyncMock(), send_message=AsyncMock())
    inter.followup = NS(send=AsyncMock())
    return inter, member


# ─── MOD-5 · Gửi bảng đóng lỗi thì bấm lại hoàn tất trên kênh cũ ─────────────

def test_mod5_ticket_retry_finishes_missing_panel_once(monkeypatch):
    async def run():
        guild, category, channel = _ticket_env(monkeypatch)
        bot = NS(dispatch=Mock())
        cog = ticket_cog.Ticket(bot)

        channel.send.side_effect = RuntimeError("missing send permission")
        inter1, member = _component(guild, "ticket:btn:3")
        await cog.on_interaction(inter1)

        assert guild.create_text_channel.await_count == 1
        assert bot.dispatch.call_count == 0
        assert channel.send.await_count == 1
        assert len(cog._pending_tickets) == 1

        # Quyền gửi hồi phục: cùng người, cùng nút, cùng guild -> hoàn tất bảng.
        channel.send.side_effect = None
        guild.create_text_channel.reset_mock()
        inter2, _ = _component(guild, "ticket:btn:3")
        await cog.on_interaction(inter2)

        assert guild.create_text_channel.await_count == 0, "không được tạo kênh thứ hai"
        assert channel.send.await_count == 2
        assert bot.dispatch.call_count == 1
        assert bot.dispatch.call_args.args[0] == "ticket_action"
        assert bot.dispatch.call_args.args[3] == "open"
        assert not cog._pending_tickets

        # Bấm lần nữa khi đã có kênh -> báo đã tồn tại, không dispatch thêm.
        inter3, _ = _component(guild, "ticket:btn:3")
        await cog.on_interaction(inter3)
        assert bot.dispatch.call_count == 1
        assert guild.create_text_channel.await_count == 0

    asyncio.run(run())


def test_mod5_ticket_serializes_same_guild_user_button(monkeypatch):
    async def run():
        guild, category, channel = _ticket_env(monkeypatch)
        bot = NS(dispatch=Mock())
        cog = ticket_cog.Ticket(bot)

        original_send = AsyncMock()
        channel.send = original_send
        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_send(**kw):
            started.set()
            await gate.wait()
            return await original_send(**kw)

        channel.send = AsyncMock(side_effect=slow_send)
        inter1, _ = _component(guild, "ticket:btn:3")
        inter2, _ = _component(guild, "ticket:btn:3")
        task1 = asyncio.create_task(cog.on_interaction(inter1))
        await started.wait()
        task2 = asyncio.create_task(cog.on_interaction(inter2))
        await asyncio.sleep(0)
        # Request thứ hai phải chờ khóa, chưa tạo kênh thứ hai.
        assert guild.create_text_channel.await_count == 1
        gate.set()
        await asyncio.gather(task1, task2)
        assert guild.create_text_channel.await_count == 1
        assert bot.dispatch.call_count == 1

    asyncio.run(run())


# ─── MOD-6 · Chỉ dispatch close sau khi xóa kênh thành công ──────────────────

def test_mod6_ticket_close_dispatches_only_after_delete_success(monkeypatch):
    async def run():
        guild, category, channel = _ticket_env(monkeypatch)
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        monkeypatch.setattr(ticket_cog.asyncio, "sleep", fast_sleep)
        bot = NS(dispatch=Mock())
        cog = ticket_cog.Ticket(bot)

        channel.delete.side_effect = RuntimeError("discord 500")
        inter1, member = _component(guild, "ticket:close", channel=channel)
        await cog.on_interaction(inter1)

        assert bot.dispatch.call_count == 0, "không dispatch close khi xóa thất bại"
        assert inter1.followup.send.await_count >= 1
        err_text = inter1.followup.send.call_args.args[0]
        assert "500" in err_text
        assert not cog._closing_channels, "khóa phải được giải phóng để thử lại"

        channel.delete.side_effect = None
        inter2, _ = _component(guild, "ticket:close", channel=channel)
        await cog.on_interaction(inter2)
        assert channel.delete.await_count == 2
        assert bot.dispatch.call_count == 1
        assert bot.dispatch.call_args.args[0] == "ticket_action"
        assert bot.dispatch.call_args.args[3] == "close"

    asyncio.run(run())


def test_mod6_ticket_close_second_click_is_rejected_while_in_progress(monkeypatch):
    async def run():
        guild, category, channel = _ticket_env(monkeypatch)
        real_sleep = asyncio.sleep

        async def fast_sleep(_delay):
            await real_sleep(0)

        monkeypatch.setattr(ticket_cog.asyncio, "sleep", fast_sleep)
        bot = NS(dispatch=Mock())
        cog = ticket_cog.Ticket(bot)

        gate = asyncio.Event()
        started = asyncio.Event()

        async def slow_delete(**kw):
            started.set()
            await gate.wait()

        channel.delete.side_effect = slow_delete
        inter1, _ = _component(guild, "ticket:close", channel=channel)
        task1 = asyncio.create_task(cog.on_interaction(inter1))
        await started.wait()

        inter2, _ = _component(guild, "ticket:close", channel=channel)
        await cog.on_interaction(inter2)
        assert channel.delete.await_count == 1
        assert inter2.followup.send.await_count >= 1

        gate.set()
        await task1
        assert bot.dispatch.call_count == 1

    asyncio.run(run())


# ─── MOD-7 · TempVoice tạo phòng xong nhưng ghi DB lỗi ───────────────────────

def _tempvoice_env(monkeypatch):
    new_voice = NS(
        id=500,
        name="Room Alice",
        mention="<#500>",
        members=[],
        delete=AsyncMock(),
        send=AsyncMock(),
        guild=None,
    )
    category = NS(id=20)
    channels = {500: new_voice}
    guild = NS(
        id=1,
        default_role=H(id=0),
        get_channel=lambda cid: channels.get(cid),
        fetch_channel=AsyncMock(return_value=new_voice),
        create_voice_channel=AsyncMock(return_value=new_voice),
    )
    new_voice.guild = guild
    monkeypatch.setattr(tv, "async_is_module_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(tv, "async_get_tempvoice_settings", AsyncMock(return_value={
        "enabled": 1,
        "hub_channel_id": "99",
        "category_id": "20",
        "name_template": "Room {user}",
        "default_limit": 0,
    }))
    monkeypatch.setattr(tv, "async_get_guild_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(tv, "async_remove_active_temp_channel", AsyncMock())
    return guild, new_voice, category


def test_mod7_tracking_failure_revokes_empty_new_room(monkeypatch):
    async def run():
        guild, new_voice, category = _tempvoice_env(monkeypatch)
        monkeypatch.setattr(tv, "async_add_active_temp_channel", AsyncMock(side_effect=RuntimeError("db locked")))
        monkeypatch.setattr(tv, "async_get_active_temp_channel", AsyncMock(return_value=None))
        cog = tv.TempVoice(NS(guilds=[guild]))
        member = H(id=7, bot=False, guild=guild, display_name="Alice", name="alice", mention="<@7>", move_to=AsyncMock())
        await cog.on_voice_state_update(member, NS(channel=None), NS(channel=NS(id=99, category=category)))

        assert guild.create_voice_channel.await_count == 1
        assert new_voice.delete.await_count == 1, "phải thu hồi đúng phòng vừa tạo còn trống"
        assert member.move_to.await_count == 0
        assert not cog._pending_tracking

    asyncio.run(run())


def test_mod7_unconfirmed_tracking_kept_and_retried_by_cleanup(monkeypatch):
    async def run():
        guild, new_voice, category = _tempvoice_env(monkeypatch)
        monkeypatch.setattr(tv, "async_add_active_temp_channel", AsyncMock(side_effect=RuntimeError("db locked")))
        monkeypatch.setattr(tv, "async_get_active_temp_channel", AsyncMock(side_effect=RuntimeError("read failed")))
        monkeypatch.setattr(tv, "get_active_temp_channels", lambda gid: [])
        cog = tv.TempVoice(NS(guilds=[guild]))
        member = H(id=7, bot=False, guild=guild, display_name="Alice", name="alice", mention="<@7>", move_to=AsyncMock())
        await cog.on_voice_state_update(member, NS(channel=None), NS(channel=NS(id=99, category=category)))

        assert "500" in cog._pending_tracking
        assert new_voice.delete.await_count == 0

        # DB hoạt động lại ở vòng quét kế tiếp -> dọn đúng phòng đã giữ ID.
        monkeypatch.setattr(tv, "async_get_active_temp_channel", AsyncMock(return_value=None))
        await cog.cleanup_empty_channels()
        assert new_voice.delete.await_count == 1
        assert not cog._pending_tracking

    asyncio.run(run())


def test_mod7_tracking_failure_with_occupant_keeps_id_and_retries_tracking(monkeypatch):
    async def run():
        guild, new_voice, category = _tempvoice_env(monkeypatch)
        new_voice.members = [NS(id=7)]
        monkeypatch.setattr(tv, "async_add_active_temp_channel", AsyncMock(side_effect=RuntimeError("db locked")))
        monkeypatch.setattr(tv, "async_get_active_temp_channel", AsyncMock(return_value=None))
        monkeypatch.setattr(tv, "get_active_temp_channels", lambda gid: [])
        cog = tv.TempVoice(NS(guilds=[guild]))
        member = H(id=7, bot=False, guild=guild, display_name="Alice", name="alice", mention="<@7>", move_to=AsyncMock())
        await cog.on_voice_state_update(member, NS(channel=None), NS(channel=NS(id=99, category=category)))

        assert "500" in cog._pending_tracking
        assert new_voice.delete.await_count == 0, "không được xóa phòng còn người"

        # Vòng sau DB ghi được -> theo dõi lại phòng để không mất khả năng dọn.
        add_mock = AsyncMock()
        monkeypatch.setattr(tv, "async_add_active_temp_channel", add_mock)
        await cog.cleanup_empty_channels()
        assert add_mock.await_count == 1
        assert not cog._pending_tracking

    asyncio.run(run())


def test_mod7_write_error_but_row_exists_continues_normally(monkeypatch):
    async def run():
        guild, new_voice, category = _tempvoice_env(monkeypatch)
        monkeypatch.setattr(tv, "async_add_active_temp_channel", AsyncMock(side_effect=RuntimeError("transient")))
        monkeypatch.setattr(
            tv, "async_get_active_temp_channel",
            AsyncMock(return_value={"channel_id": "500", "guild_id": "1", "owner_id": "7"}),
        )
        cog = tv.TempVoice(NS(guilds=[guild]))
        member = H(id=7, bot=False, guild=guild, display_name="Alice", name="alice", mention="<@7>", move_to=AsyncMock())
        await cog.on_voice_state_update(member, NS(channel=None), NS(channel=NS(id=99, category=category)))

        assert new_voice.delete.await_count == 0
        assert member.move_to.await_count == 1
        assert new_voice.send.await_count == 1

    asyncio.run(run())


# ─── WEB-8 · Tổng tiền lưu thông không cap 1000 tài khoản ────────────────────

def test_web8_total_circulating_counts_all_accounts_in_guild(temp_db):
    import dashboard.blueprints.guild as guild_bp

    rows = [("g1", f"u{i}", 10, 5) for i in range(1005)]
    rows.append(("g2", "rich", 999999, 999999))
    with db.get_db_connection() as conn:
        conn.executemany(
            "INSERT INTO economy_users (guild_id, user_id, wallet, bank) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()

    assert guild_bp._total_circulating("g1") == 1005 * 15
    assert guild_bp._total_circulating("g2") == 999999 * 2
    assert guild_bp._total_circulating("missing") == 0
    top = db.get_top_economy_users("g1", limit=1)
    assert top[0]["total"] == 15


def test_web8_economy_page_shows_full_total(flask_ready, client, temp_db):
    from conftest import login, MOCK_GUILD_ID

    rows = [(MOCK_GUILD_ID, f"u{i}", 10, 5) for i in range(1005)]
    with db.get_db_connection() as conn:
        conn.executemany(
            "INSERT INTO economy_users (guild_id, user_id, wallet, bank) VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()

    login(client)
    resp = client.get(f"/dashboard/{MOCK_GUILD_ID}/economy")
    assert resp.status_code == 200
    assert "15,075" in resp.get_data(as_text=True)
