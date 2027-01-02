"""
events.py — Giveaway, nhắc hẹn, kết hôn/tương tác fun, sinh nhật, phòng voice tạm.

Tách từ `database.py` (Giai đoạn 3.3).
"""

import json
import logging
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

import aiosqlite

from cache import cache

from .conn import _connect_async, _connect_sync, _row_to_dict, get_db_connection, get_db_path

logger = logging.getLogger("ZerynBot.Database")

async def async_create_giveaway(guild_id: str, channel_id: str, message_id: str, host_id: str, prize: str, winners_count: int, end_at: int, req_role_id: str = None, req_account_age_days: int = 0):
    async with _connect_async() as db:
        await db.execute("""
            INSERT INTO giveaways (guild_id, channel_id, message_id, host_id, prize, winners_count, end_at, req_role_id, req_account_age_days)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (guild_id, channel_id, message_id, host_id, prize, winners_count, end_at, req_role_id, req_account_age_days))
        await db.commit()

async def async_get_giveaway(message_id: str) -> dict:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM giveaways WHERE message_id = ?", (message_id,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

async def async_update_giveaway(message_id: str, participants_json: str = None, ended: int = None):
    async with _connect_async() as db:
        if participants_json is not None and ended is not None:
            await db.execute("UPDATE giveaways SET participants_json = ?, ended = ? WHERE message_id = ?", (participants_json, ended, message_id))
        elif participants_json is not None:
            await db.execute("UPDATE giveaways SET participants_json = ? WHERE message_id = ?", (participants_json, message_id))
        elif ended is not None:
            await db.execute("UPDATE giveaways SET ended = ? WHERE message_id = ?", (ended, message_id))
        await db.commit()

async def async_toggle_giveaway_participant(message_id: str, user_id: str):
    """Thêm/bỏ một người khỏi danh sách tham gia bằng ĐÚNG MỘT câu SQL.

    Bản cũ ở cog: đọc `participants_json` -> sửa list trong Python -> ghi cả blob về.
    Hai lượt bấm song song cùng đọc một trạng thái, nên người bấm sau đè mất người bấm
    trước và số người tham gia lệch mà không có lỗi nào được log. Toggle trực tiếp trong
    SQL (JSON1, có sẵn trên cả local 3.45 lẫn Termux 3.53) nên không còn cửa sổ tranh
    chấp. Trả về None nếu giveaway không tồn tại hoặc đã kết thúc.
    """
    async with _connect_async() as db:
        async with db.execute("""
            UPDATE giveaways
            SET participants_json = CASE
                WHEN EXISTS (
                    SELECT 1 FROM json_each(COALESCE(participants_json, '[]')) WHERE value = ?
                )
                THEN (
                    SELECT json_group_array(value)
                    FROM json_each(COALESCE(participants_json, '[]')) WHERE value <> ?
                )
                ELSE json_insert(COALESCE(participants_json, '[]'), '$[#]', ?)
            END
            WHERE message_id = ? AND ended = 0 AND end_at > unixepoch()
            RETURNING participants_json
        """, (user_id, user_id, user_id, message_id)) as cur:
            row = await cur.fetchone()
        await db.commit()

    if not row:
        return None
    try:
        participants = json.loads(row[0]) if row[0] else []
    except (TypeError, ValueError):
        logger.warning(f"[Giveaway] participants_json không parse được cho {message_id}")
        participants = []
    return {"participants": participants, "joined": user_id in participants}


async def async_claim_giveaway_delivery(message_id: str, *, now=None, lease_seconds=300):
    """Freeze entries + winners and lease delivery in one SQLite transaction.

    No Discord IO inside the transaction. Expired claims recover the SAME draw.
    A lease prevents concurrent workers normally; a paused worker past expiry can
    still send, so Discord delivery is at-least-once, never exactly-once.
    """
    import random
    now = time.time() if now is None else float(now)
    async with _connect_async() as db:
        await db.execute("BEGIN IMMEDIATE")
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM giveaways WHERE message_id = ? ORDER BY id LIMIT 1", (message_id,)) as cur:
            row = await cur.fetchone()
        if not row:
            await db.rollback()
            return None
        gw = dict(row)
        if gw['announced_at'] or gw['delivery_lease_until'] > now or (gw['ended'] and gw['winners_json'] is None):
            await db.rollback()
            return None
        # Chưa tới giờ kết thúc thì không được chốt sớm/trao thưởng sớm.
        if not gw['ended'] and float(gw['end_at'] or 0) > now:
            await db.rollback()
            return None
        if not gw['ended']:
            participants = json.loads(gw['participants_json'] or '[]')
            if not isinstance(participants, list):
                raise ValueError('Giveaway participants must be a list')
            participants = list(dict.fromkeys(str(p) for p in participants))
            winners = random.sample(participants, min(len(participants), max(0, int(gw['winners_count']))))
            gw['winners_json'] = json.dumps(winners)
        token = uuid.uuid4().hex
        await db.execute("""UPDATE giveaways SET ended = 1, winners_json = ?,
            delivery_token = ?, delivery_lease_until = ? WHERE id = ?""",
            (gw['winners_json'], token, now + lease_seconds, gw['id']))
        await db.commit()
        gw.update(ended=1, delivery_token=token, delivery_lease_until=now + lease_seconds)
        return gw


async def async_finish_giveaway_delivery(message_id: str, token: str, *, success=True):
    """Token-fenced completion/release; a stale worker cannot erase a new lease."""
    async with _connect_async() as db:
        cur = await db.execute("""UPDATE giveaways SET delivery_token = NULL,
            delivery_lease_until = 0, announced_at = ?
            WHERE message_id = ? AND delivery_token = ?""",
            (time.time() if success else 0, message_id, token))
        await db.commit()
        return cur.rowcount > 0


async def async_get_pending_giveaway_deliveries() -> list:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""SELECT * FROM giveaways WHERE ended = 1
            AND winners_json IS NOT NULL AND announced_at = 0""") as cur:
            return [dict(row) for row in await cur.fetchall()]


async def async_get_active_giveaways() -> list:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM giveaways WHERE ended = 0") as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

async def async_add_reminder(user_id: str, guild_id: str, channel_id: str, reason: str,
                             remind_at: int, is_dm: int = 0) -> int:
    """Add a new reminder for user. Giữ guild_id cả khi gửi DM để còn ngôn ngữ."""
    async with _connect_async() as db:
        cur = await db.execute("""
            INSERT INTO reminders (user_id, guild_id, channel_id, reason, remind_at, is_dm)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (user_id, guild_id, channel_id, reason, remind_at, int(bool(is_dm))))
        await db.commit()
        return cur.lastrowid

async def async_get_due_reminders(now_ts: int) -> list:
    """Fetch all reminders that are due to be triggered (remind_at <= now_ts)."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM reminders WHERE remind_at <= ? ORDER BY remind_at ASC LIMIT 50", (now_ts,)) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

async def async_delete_reminder(reminder_id: int):
    """Delete a reminder by ID after triggering or user cancellation."""
    async with _connect_async() as db:
        await db.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
        await db.commit()


async def async_set_reminder_attempts(reminder_id: int, attempts: int):
    """Ghi số lần đã thử gửi cho một nhắc nhở chưa gửi được (để cycle sau thử tiếp)."""
    async with _connect_async() as db:
        await db.execute("UPDATE reminders SET attempts = ? WHERE id = ?", (int(attempts), reminder_id))
        await db.commit()

async def async_get_reminder(reminder_id: int, user_id: str) -> dict | None:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM reminders WHERE id = ? AND user_id = ?", (int(reminder_id), str(user_id))
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

async def async_get_user_reminders(user_id: str, guild_id: str = None) -> list:
    """Fetch active upcoming reminders for a user."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        if guild_id:
            query = "SELECT * FROM reminders WHERE user_id = ? AND guild_id = ? ORDER BY remind_at ASC LIMIT 20"
            params = (user_id, guild_id)
        else:
            query = "SELECT * FROM reminders WHERE user_id = ? ORDER BY remind_at ASC LIMIT 20"
            params = (user_id,)
        async with db.execute(query, params) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

async def async_get_marriage(guild_id: str, user_id: str) -> dict | None:
    """Get the marriage record for a user (either as user1 or user2)."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM user_marriages WHERE guild_id = ? AND (user1_id = ? OR user2_id = ?)",
            (guild_id, user_id, user_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

async def async_create_marriage(guild_id: str, user1_id: str, user2_id: str) -> int:
    """Create a marriage between two users atomically.

    Returns the new ID, or 0 when either user is already married in this guild.
    The existence check covers both IDs in both columns and runs inside the same
    BEGIN IMMEDIATE transaction as the INSERT so two pending proposals cannot both
    succeed for the same member.
    """
    async with _connect_async() as db:
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("""
            SELECT 1 FROM user_marriages
            WHERE guild_id = ? AND (user1_id IN (?, ?) OR user2_id IN (?, ?))
            LIMIT 1
        """, (guild_id, user1_id, user2_id, user1_id, user2_id)) as cur:
            exists = await cur.fetchone()
        if exists:
            await db.rollback()
            return 0
        cur = await db.execute("""
            INSERT INTO user_marriages (guild_id, user1_id, user2_id)
            VALUES (?, ?, ?)
        """, (guild_id, user1_id, user2_id))
        await db.commit()
        return cur.lastrowid

async def async_delete_marriage(guild_id: str, user_id: str) -> bool:
    """Delete a marriage involving user_id."""
    async with _connect_async() as db:
        cur = await db.execute(
            "DELETE FROM user_marriages WHERE guild_id = ? AND (user1_id = ? OR user2_id = ?)",
            (guild_id, user_id, user_id),
        )
        await db.commit()
        return cur.rowcount > 0

async def async_add_love_points(guild_id: str, user_id: str, points: int = 1):
    """Increment love_points for a marriage."""
    async with _connect_async() as db:
        await db.execute(
            "UPDATE user_marriages SET love_points = love_points + ? WHERE guild_id = ? AND (user1_id = ? OR user2_id = ?)",
            (points, guild_id, user_id, user_id),
        )
        await db.commit()

def get_marriages_count_sync(guild_id: str) -> int:
    """Sync — count marriages in guild (for dashboard)."""
    with _connect_sync() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM user_marriages WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        return row[0] if row else 0

async def async_increment_fun_interaction(guild_id: str, user_id: str, target_id: str, action: str) -> int:
    """Tăng số lần tương tác giữa user và target cho một action. Trả về số mới.

    `last_used` được cập nhật trong cùng câu lệnh để `async_prune_old_data` có thể
    dọn các tương tác cũ (bảng này chỉ đếm "gần đây").
    """
    now = time.time()
    async with _connect_async() as db:
        await db.execute("""
            INSERT INTO fun_interactions (guild_id, user_id, target_id, action, count, last_used)
            VALUES (?, ?, ?, ?, 1, ?)
            ON CONFLICT(guild_id, user_id, target_id, action)
            DO UPDATE SET count = count + 1, last_used = excluded.last_used
        """, (guild_id, user_id, target_id, action, now))
        await db.commit()
        async with db.execute("""
            SELECT count FROM fun_interactions
            WHERE guild_id = ? AND user_id = ? AND target_id = ? AND action = ?
        """, (guild_id, user_id, target_id, action)) as cur:
            row = await cur.fetchone()
            return row[0] if row else 1

async def async_get_fun_interaction_count(guild_id: str, user_id: str, target_id: str, action: str) -> int:
    """Get interaction count between user and target for a given action."""
    async with _connect_async() as db:
        async with db.execute("""
            SELECT count FROM fun_interactions
            WHERE guild_id = ? AND user_id = ? AND target_id = ? AND action = ?
        """, (guild_id, user_id, target_id, action)) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0

async def async_set_birthday(user_id: str, day: int, month: int, year: int | None = None):
    """Set or update a user's birthday."""
    async with _connect_async() as db:
        await db.execute("""
            INSERT INTO user_birthdays (user_id, day, month, year, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET day=excluded.day, month=excluded.month, year=excluded.year, updated_at=CURRENT_TIMESTAMP
        """, (user_id, day, month, year))
        await db.commit()

async def async_get_birthday(user_id: str) -> dict | None:
    """Get a user's birthday."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM user_birthdays WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

async def async_remove_birthday(user_id: str) -> bool:
    """Remove a user's birthday."""
    async with _connect_async() as db:
        cur = await db.execute("DELETE FROM user_birthdays WHERE user_id = ?", (user_id,))
        await db.commit()
        return cur.rowcount > 0

async def async_get_birthdays_today(day: int, month: int) -> list:
    """Get all users whose birthday is today."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM user_birthdays WHERE day = ? AND month = ?", (day, month)
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

async def async_get_upcoming_birthdays(current_month: int, current_day: int, limit: int = 10,
                                       member_ids=None) -> list:
    """Get upcoming birthdays sorted by nearest date (distance, user_id).

    Khi có `member_ids` (tập ID thành viên của một máy chủ), chỉ trả về người
    thuộc máy chủ đó và phân trang ổn định theo (distance, user_id) cho tới khi
    đủ `limit` người hoặc hết dữ liệu. Nếu không lọc theo member_ids thì giữ
    nguyên hành vi cũ: LIMIT toàn cục theo thứ tự ổn định.
    """
    limit = max(0, int(limit))
    if limit == 0:
        return []
    distance_sql = """
        SELECT *,
            CASE
                WHEN (month > ? OR (month = ? AND day >= ?)) THEN (month - ?) * 31 + (day - ?)
                ELSE (month + 12 - ?) * 31 + (day - ?)
            END AS distance
        FROM user_birthdays
    """
    distance_params = (
        current_month, current_month, current_day, current_month, current_day,
        current_month, current_day,
    )
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        if member_ids is None:
            # Caller cũ của /birthday list xin limit=100 rồi tự lọc theo thành
            # viên guild. Nếu vẫn cắt LIMIT 100 toàn cục thì 100+ sinh nhật của
            # guild khác sẽ đẩy hết thành viên guild mình ra ngoài; với batch
            # lớn như vậy trả đủ dữ liệu để caller lọc, vẫn theo thứ tự ổn định.
            if limit >= 100:
                sql = distance_sql + " ORDER BY distance ASC, user_id ASC"
                params = distance_params
            else:
                sql = distance_sql + " ORDER BY distance ASC, user_id ASC LIMIT ?"
                params = (*distance_params, limit)
            async with db.execute(sql, params) as cur:
                return [dict(r) for r in await cur.fetchall()]

        allowed = {str(x) for x in member_ids}
        if not allowed:
            return []
        results = []
        page_size = max(limit, 100)
        offset = 0
        while len(results) < limit:
            async with db.execute(
                distance_sql + " ORDER BY distance ASC, user_id ASC LIMIT ? OFFSET ?",
                (*distance_params, page_size, offset),
            ) as cur:
                rows = await cur.fetchall()
            if not rows:
                break
            offset += len(rows)
            for row in rows:
                if str(row["user_id"]) in allowed:
                    results.append(dict(row))
                    if len(results) >= limit:
                        break
            if len(rows) < page_size:
                break
        return results

async def async_get_birthday_settings(guild_id: str) -> dict:
    """Get birthday settings for a guild."""
    defaults = {
        "guild_id": guild_id, "enabled": 1, "channel_id": None,
        "role_id": None, "message_template": None,
        "gift_coins": 500, "gift_xp": 200,
    }
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM birthday_settings WHERE guild_id = ?", (guild_id,)) as cur:
            row = await cur.fetchone()
            if row:
                return dict(row)
    return defaults

async def async_upsert_birthday_settings(guild_id: str, **fields):
    """Insert or update birthday settings."""
    allow = {"enabled", "channel_id", "role_id", "message_template", "gift_coins", "gift_xp"}
    fields = {k: v for k, v in fields.items() if k in allow}
    async with _connect_async() as db:
        await db.execute("INSERT OR IGNORE INTO birthday_settings (guild_id) VALUES (?)", (guild_id,))
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            await db.execute(
                f"UPDATE birthday_settings SET {set_clause} WHERE guild_id = ?",
                [*fields.values(), guild_id],
            )
        await db.commit()

async def async_add_temp_role(guild_id: str, user_id: str, role_id: str, expire_at: float) -> None:
    async with _connect_async() as db:
        await db.execute(
            "INSERT INTO temp_roles (guild_id, user_id, role_id, expire_at) VALUES (?, ?, ?, ?)",
            (str(guild_id), str(user_id), str(role_id), float(expire_at)),
        )
        await db.commit()

async def async_get_expired_temp_roles(now_ts: float, limit: int = 50) -> list:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT * FROM temp_roles WHERE expire_at <= ? ORDER BY expire_at ASC LIMIT ?",
            (float(now_ts), int(limit)),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

async def async_delete_temp_role(row_id: int) -> bool:
    async with _connect_async() as db:
        cur = await db.execute("DELETE FROM temp_roles WHERE id = ?", (int(row_id),))
        await db.commit()
        return cur.rowcount > 0

async def async_fail_temp_role(row_id: int, max_attempts: int = 3) -> bool:
    """Tăng attempts; trả True nếu đã xoá row sau khi vượt trần (bỏ cuộc)."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            "UPDATE temp_roles SET attempts = attempts + 1 WHERE id = ?", (int(row_id),)
        )
        async with db.execute("SELECT attempts FROM temp_roles WHERE id = ?", (int(row_id),)) as cur:
            row = await cur.fetchone()
        attempts = int(row["attempts"]) if row else max_attempts
        deleted = False
        if attempts >= int(max_attempts):
            await db.execute("DELETE FROM temp_roles WHERE id = ?", (int(row_id),))
            deleted = True
        await db.commit()
        return deleted

def get_birthday_settings_sync(guild_id: str) -> dict:
    """Sync — get birthday settings (for dashboard)."""
    defaults = {
        "guild_id": guild_id, "enabled": 1, "channel_id": None,
        "role_id": None, "message_template": None,
        "gift_coins": 500, "gift_xp": 200,
    }
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM birthday_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        if row:
            return _row_to_dict(row)
    return defaults

def upsert_birthday_settings_sync(guild_id: str, **fields):
    """Sync — upsert birthday settings (for dashboard)."""
    with _connect_sync() as conn:
        conn.execute("INSERT OR IGNORE INTO birthday_settings (guild_id) VALUES (?)", (guild_id,))
        if fields:
            set_clause = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(
                f"UPDATE birthday_settings SET {set_clause} WHERE guild_id = ?",
                [*fields.values(), guild_id],
            )
        conn.commit()

def get_birthdays_this_month_count(guild_id: str, month: int, member_ids=None) -> int:
    """Đếm sinh nhật trong tháng; nếu có member_ids thì chỉ đếm người thuộc guild."""
    if member_ids is None:
        with _connect_sync() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM user_birthdays WHERE month = ?", (month,)
            ).fetchone()
            return row[0] if row else 0
    allowed = {str(x) for x in member_ids}
    with _connect_sync() as conn:
        rows = conn.execute(
            "SELECT user_id FROM user_birthdays WHERE month = ?", (month,)
        ).fetchall()
        return sum(1 for r in rows if str(r[0]) in allowed)

def get_tempvoice_settings(guild_id: str) -> dict:
    """Sync — Get tempvoice settings."""
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tempvoice_settings WHERE guild_id = ?", (guild_id,)).fetchone()
        if not row:
            return {"guild_id": guild_id, "enabled": 0, "hub_channel_id": "", "category_id": "", "name_template": "🔊 Phòng của {user}", "default_limit": 0}
        return _row_to_dict(row)

def update_tempvoice_settings(guild_id: str, enabled: int, hub_channel_id: str, category_id: str, name_template: str = "🔊 Phòng của {user}", default_limit: int = 0) -> None:
    """Sync — Update tempvoice settings."""
    with _connect_sync() as conn:
        conn.execute("""
            INSERT INTO tempvoice_settings (guild_id, enabled, hub_channel_id, category_id, name_template, default_limit)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                enabled=excluded.enabled,
                hub_channel_id=excluded.hub_channel_id,
                category_id=excluded.category_id,
                name_template=excluded.name_template,
                default_limit=excluded.default_limit
        """, (guild_id, enabled, hub_channel_id, category_id, name_template, default_limit))
        conn.commit()

def get_active_temp_channels(guild_id: str) -> list:
    """Sync — List currently active temporary voice channels."""
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM tempvoice_active WHERE guild_id = ? ORDER BY created_at DESC", (guild_id,)).fetchall()
        return [_row_to_dict(r) for r in rows]


def delete_tempvoice_channel(guild_id: str, channel_id: str) -> None:
    """Sync — Xoá 1 phòng voice tạm (scope theo guild_id, dùng cho dashboard).

    Đi qua `get_db_connection()` để giữ đúng bộ PRAGMA per-connection
    (busy_timeout=15000, cache_size, mmap_size...) và đóng connection tường minh
    — mở `sqlite3.connect(DB_PATH)` thô sẽ mất toàn bộ tuning IO.
    """
    with get_db_connection() as conn:
        conn.execute(
            "DELETE FROM tempvoice_active WHERE channel_id = ? AND guild_id = ?",
            (channel_id, guild_id),
        )
        conn.commit()

async def async_get_tempvoice_settings(guild_id: str) -> dict:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM tempvoice_settings WHERE guild_id = ?", (guild_id,)) as cur:
            row = await cur.fetchone()
            if not row:
                return {"guild_id": guild_id, "enabled": 0, "hub_channel_id": "", "category_id": "", "name_template": "🔊 Phòng của {user}", "default_limit": 0}
            return dict(row)

async def async_add_active_temp_channel(channel_id: str, guild_id: str, owner_id: str) -> None:
    async with _connect_async() as db:
        await db.execute("""
            INSERT OR REPLACE INTO tempvoice_active (channel_id, guild_id, owner_id, is_locked)
            VALUES (?, ?, ?, 0)
        """, (channel_id, guild_id, owner_id))
        await db.commit()

async def async_remove_active_temp_channel(channel_id: str) -> None:
    async with _connect_async() as db:
        await db.execute("DELETE FROM tempvoice_active WHERE channel_id = ?", (channel_id,))
        await db.commit()

async def async_get_active_temp_channel(channel_id: str) -> dict | None:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM tempvoice_active WHERE channel_id = ?", (channel_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

async def async_update_temp_channel_lock(channel_id: str, is_locked: int) -> None:
    async with _connect_async() as db:
        await db.execute("UPDATE tempvoice_active SET is_locked = ? WHERE channel_id = ?", (is_locked, channel_id))
        await db.commit()
