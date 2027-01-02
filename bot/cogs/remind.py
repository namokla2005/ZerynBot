"""
Cog: Remind (v2) — Hệ thống nhắc nhở & hẹn giờ thông minh (/remindme, /reminders, /delreminder)
"""
import sys, os, time as _time, re, logging
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import discord
from discord import app_commands
from discord.ext import commands, tasks
from datetime import datetime, timezone, timedelta
import config
from database import (
    async_get_guild_settings,
    async_is_module_enabled,
    async_add_reminder,
    async_get_reminder,
    async_get_due_reminders,
    async_delete_reminder,
    async_set_reminder_attempts,
    async_get_user_reminders
)
from i18n import tr
try:
    from emojis import e, embed_title, clean_title
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, embed_title, clean_title

log = logging.getLogger("BotV2.Remind")

# Số lần thử gửi tối đa cho một nhắc nhở trước khi bỏ + log (user đã duyệt: 3).
# Loop chạy mỗi 60s → cửa sổ retry ~3 phút, đủ cho một chợp mạng, không thành
# hàng đợi rác quét mãi trên thiết bị 6GB.
REMIND_MAX_ATTEMPTS = 3


def parse_time_duration(time_str: str) -> int | None:
    """
    Chuyển đổi chuỗi thời gian thành số giây (seconds).
    Hỗ trợ:
    - 30s, 10m, 1h, 2h30m, 1d, 2d, 1w
    - 20:30, 08:00 (Hẹn giờ theo mốc giờ trong ngày)
    - Số nguyên đơn thuần (mặc định hiểu là phút, ví dụ: '10' -> 600s)
    """
    time_str = time_str.strip().lower()
    if not time_str:
        return None

    # 1. Kiểm tra định dạng giờ:phút (vd: 20:30 hoặc 08:15)
    time_match = re.match(r"^(\d{1,2}):(\d{2})$", time_str)
    if time_match:
        hour, minute = int(time_match.group(1)), int(time_match.group(2))
        if 0 <= hour < 24 and 0 <= minute < 60:
            now_dt = datetime.now()  # noqa: DTZ005 — giờ local (HH:MM) có chủ đích
            target_dt = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target_dt <= now_dt:
                target_dt += timedelta(days=1)
            diff = int((target_dt - now_dt).total_seconds())
            return diff if diff > 0 else None

    # 2. Kiểm tra định dạng số đơn thuần (hiểu là phút)
    if time_str.isdigit():
        return int(time_str) * 60

    # 3. Kiểm tra định dạng kết hợp: 1d2h30m10s
    pattern = r'(?:(\d+)\s*w)?\s*(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?\s*(?:(\d+)\s*s)?'
    match = re.match(f"^{pattern}$", time_str)
    if match and any(match.groups()):
        weeks   = int(match.group(1) or 0)
        days    = int(match.group(2) or 0)
        hours   = int(match.group(3) or 0)
        minutes = int(match.group(4) or 0)
        seconds = int(match.group(5) or 0)
        total_seconds = (weeks * 604800) + (days * 86400) + (hours * 3600) + (minutes * 60) + seconds
        return total_seconds if total_seconds > 0 else None

    return None


class Remind(commands.Cog):
    """Module Nhắc nhở & Hẹn giờ thông minh."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.reminder_task.start()

    def cog_unload(self):
        self.reminder_task.cancel()

    async def cog_before_invoke(self, ctx: commands.Context):
        if ctx.interaction and (ctx.command.name == 'reminders' or ctx.kwargs.get('dm')):
            if not ctx.interaction.response.is_done():
                await ctx.defer(ephemeral=True)
        if not ctx.guild:
            return
        if not await async_is_module_enabled(str(ctx.guild.id), "remind"):
            s = await async_get_guild_settings(str(ctx.guild.id))
            await ctx.send(tr(s, "remind.module_disabled"), ephemeral=True)
            raise commands.CommandError("Remind module is disabled")

    # 60s (thay vì 30s): giảm số lần đánh thức CPU/query SQLite trên Termux.
    # Đánh đổi: nhắc nhở có thể trễ tối đa 60s so với thời điểm đặt.
    @tasks.loop(seconds=60)
    async def reminder_task(self):
        """Quét và gửi các thông báo nhắc nhở đến hạn mỗi 60 giây."""
        await self._deliver_due_reminders()

    async def _deliver_due_reminders(self) -> None:
        """Gửi mọi nhắc nhở đến hạn, mỗi row một lần try/except RIÊNG.

        Bản cũ bọc cả vòng `for` trong MỘT `try` rồi `except Exception: pass`: chỉ cần
        một row hỏng (`int(user_id)` với user_id không phải số, embed build lỗi, thiếu
        key dịch...) là toàn bộ batch abort, không để lại dòng log nào, và chu kỳ 60s
        sau lại dừng đúng ở row đó — mọi nhắc nhở xếp sau chết đói vĩnh viễn.
        """
        try:
            due = await async_get_due_reminders(int(_time.time()))
        except Exception:
            log.exception("[Remind] Không đọc được danh sách nhắc nhở đến hạn")
            return

        for r in due:
            try:
                await self._deliver_one(r)
            except Exception:
                log.exception(f"[Remind] Nhắc nhở #{r.get('id')} raise lỗi khi xử lý")
                await self._register_failed_attempt(r)

    async def _deliver_one(self, r: dict) -> None:
        remind_id = r["id"]
        user_id = int(r["user_id"])
        guild_id_str = r.get("guild_id") or ""
        channel_id = int(r["channel_id"]) if r.get("channel_id") else None
        reason = r["reason"]

        s = await async_get_guild_settings(guild_id_str) if guild_id_str else {}

        # 1. Tìm user
        user = self.bot.get_user(user_id)
        if not user:
            try:
                user = await self.bot.fetch_user(user_id)
            except Exception:
                user = None

        embed = discord.Embed(
            title=embed_title("zb_reminder", tr(s, "remind.due_title")),
            description=tr(s, "remind.due_content", reason=reason),
            color=config.COLOR_PING,
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_footer(
            text=tr(s, "remind.footer_bot"),
            icon_url=self.bot.user.display_avatar.url if self.bot.user else None
        )

        sent = False
        # 2. Thử gửi vào kênh chat ban đầu
        if channel_id:
            channel = self.bot.get_channel(channel_id)
            if channel and hasattr(channel, "send"):
                try:
                    mention_str = user.mention if user else f"<@{user_id}>"
                    await channel.send(
                        content=tr(s, "remind.due_ping", mention=mention_str),
                        embed=embed
                    )
                    sent = True
                except Exception:
                    pass

        # 3. Nếu chưa gửi được (hoặc kênh bị xóa / không có quyền), gửi qua DM
        if not sent and user:
            try:
                await user.send(
                    content=tr(s, "remind.due_dm"),
                    embed=embed
                )
                sent = True
            except Exception:
                pass

        # 4. CHỈ xóa khi đã gửi thành công. Trước đây bước này chạy vô điều kiện, nên
        # kênh mất quyền + user tắt DM (trạng thái bình thường, không phải edge case) là
        # nhắc nhở biến mất không dấu vết và người dùng không bao giờ được báo.
        if sent:
            await async_delete_reminder(remind_id)
            return
        await self._register_failed_attempt(r)

    async def _register_failed_attempt(self, r: dict) -> None:
        """Đếm thêm một lần thử; bỏ nhắc nhở sau REMIND_MAX_ATTEMPTS lần và log lại."""
        remind_id = r["id"]
        attempts = int(r.get("attempts") or 0) + 1
        try:
            if attempts >= REMIND_MAX_ATTEMPTS:
                await async_delete_reminder(remind_id)
                log.warning(
                    f"[Remind] Bỏ nhắc nhở #{remind_id} của user {r.get('user_id')} sau {attempts} lần "
                    "không gửi được (cả kênh lẫn DM đều từ chối)."
                )
            else:
                await async_set_reminder_attempts(remind_id, attempts)
                log.warning(
                    f"[Remind] Chưa gửi được nhắc nhở #{remind_id} — lần {attempts}/{REMIND_MAX_ATTEMPTS}, "
                    "sẽ thử lại ở chu kỳ sau."
                )
        except Exception:
            # Row vẫn còn nguyên nên chu kỳ sau sẽ thử lại; không được để lỗi ghi DB
            # làm sập cả batch đang chạy.
            log.exception(f"[Remind] Không ghi được số lần thử cho nhắc nhở #{remind_id}")

    @reminder_task.before_loop
    async def before_reminder_task(self):
        await self.bot.wait_until_ready()

    # ─── Commands ─────────────────────────────────────────────────────────────

    async def _private_reply(self, ctx, settings, **payload):
        interaction = getattr(ctx, 'interaction', None)
        if not ctx.guild or (interaction and not interaction.is_expired()):
            return await ctx.send(ephemeral=True, **payload)
        try:
            await ctx.author.send(**payload)
        except (discord.HTTPException, OSError, AttributeError):
            await ctx.send(tr(settings, 'remind.dm_failed'))

    @commands.hybrid_command(name="remindme", aliases=["remind", "timer"], description="Đặt lịch nhắc nhở bạn sau một khoảng thời gian")
    @app_commands.describe(
        time="Thời gian nhắc (VD: 10m, 1h30m, 2d, hoặc 20:30)",
        reason="Nội dung cần nhắc nhở",
        dm="Gửi tin nhắn riêng qua DM thay vì kênh chat? (Mặc định: Không)"
    )
    async def remindme(self, ctx: commands.Context, time: str, reason: str, dm: bool = False):
        s = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else {}
        seconds = parse_time_duration(time)
        if not seconds:
            return await ctx.send(tr(s, "remind.invalid_time"), ephemeral=True)

        if seconds < 10:
            return await ctx.send(tr(s, "remind.min_time"), ephemeral=True)
        if seconds > 30 * 86400:  # 30 days max
            return await ctx.send(tr(s, "remind.max_time"), ephemeral=True)

        # Giới hạn nội dung trước khi lưu: embed lúc tạo/lúc gửi có giới hạn
        # 1024/4096 ký tự; nội dung quá dài làm mọi lần gửi thất bại rồi bị xoá.
        reason = reason.strip()[:500]

        now_ts = int(_time.time())
        target_ts = now_ts + seconds
        # Giữ guild_id cả khi gửi DM: nếu để rỗng thì lúc gửi `s={}` và
        # tr() rơi về tiếng Việt dù user đang ở server en/zh/es.
        guild_id = str(ctx.guild.id) if ctx.guild else ""
        channel_id = str(ctx.channel.id) if (ctx.guild and not dm) else ""
        is_dm = 1 if (dm or not ctx.guild) else 0

        reminder_id = await async_add_reminder(
            user_id=str(ctx.author.id),
            guild_id=guild_id,
            channel_id=channel_id,
            reason=reason,
            remind_at=target_ts,
            is_dm=is_dm,
        )

        target_text = tr(s, "remind.target_dm") if (dm or not ctx.guild) else f"💬 {ctx.channel.mention}"

        desc_lines = [
            tr(s, "remind.field_reason", reason=reason),
            tr(s, "remind.field_time", target_ts=target_ts),
            tr(s, "remind.field_target", target=target_text),
            tr(s, "remind.field_id", reminder_id=reminder_id)
        ]

        embed = discord.Embed(
            title=embed_title("zb_reminder", tr(s, "remind.success_title")),
            description="\n".join(desc_lines),
            color=config.COLOR_SUCCESS,
            timestamp=datetime.now(timezone.utc)
        )
        embed.set_footer(text=tr(s, "remind.footer_hint"), icon_url=ctx.author.display_avatar.url)
        if is_dm:
            return await self._private_reply(ctx, s, embed=embed)
        await ctx.send(embed=embed)

    @commands.hybrid_command(name="reminders", description="Xem danh sách các lời nhắc hẹn giờ đang hoạt động của bạn")
    async def reminders_list(self, ctx: commands.Context):
        s = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else {}
        reminders = await async_get_user_reminders(str(ctx.author.id))
        if not reminders:
            return await self._private_reply(ctx, s, content=tr(s, "remind.no_reminders"))

        embed = discord.Embed(
            title=embed_title("zb_reminder", tr(s, "remind.list_title", user=ctx.author.display_name)),
            color=config.COLOR_INFO,
            timestamp=datetime.now(timezone.utc)
        )
        desc_lines = []
        for r in reminders:
            ts = r["remind_at"]
            desc_lines.append(
                f"**`#{r['id']}`** • <t:{ts}:R> (<t:{ts}:d> <t:{ts}:t>)\n"
                f"└ 📝 *{r['reason'][:80]}*\n"
            )

        embed.description = "\n".join(desc_lines)
        embed.set_footer(text=tr(s, "remind.footer_hint"), icon_url=ctx.author.display_avatar.url)
        await self._private_reply(ctx, s, embed=embed)

    @commands.hybrid_command(name="delreminder", aliases=["unremind"], description="Hủy một lời nhắc hẹn giờ")
    @app_commands.describe(reminder_id="ID của lời nhắc (xem qua /reminders)")
    async def delreminder(self, ctx: commands.Context, reminder_id: int):
        s = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else {}
        # Tra trực tiếp theo (id, owner), không phụ thuộc LIMIT 20 của list.
        target = await async_get_reminder(reminder_id, str(ctx.author.id))
        if not target:
            return await ctx.send(tr(s, "remind.not_found", id=reminder_id), ephemeral=True)

        await async_delete_reminder(reminder_id)
        await ctx.send(tr(s, "remind.deleted", id=reminder_id), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Remind(bot))
