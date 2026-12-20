import discord
from discord.ext import commands
import sys
import os
import asyncio
import math
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from database import async_increment_stat
import taskbag

class Stats(commands.Cog):
    """Ghi nhận số liệu hoạt động ngầm để phục vụ cho Dashboard Analytics."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._stat_buffer: dict = {}  # {(guild_id, stat_type, stat_key): count}
        self._stats_pending = asyncio.Event()
        self._closing = False
        self._flush_in_batch = False
        # Các khóa ĐANG trong mẻ ghi và CHƯA commit xong. Khóa nào ghi xong sẽ bị
        # pop ngay để lần flush cuối không ghi lại (đếm lặp).
        self._inflight: dict | None = None
        self._flush_task = asyncio.create_task(self._flush_stats())

    def cog_unload(self):
        """Dừng gọn gàng; trả về awaitable để nơi gọi chờ mẻ đang ghi + lần ghi cuối.

        Giữ dạng hàm thường trả awaitable thay vì `async def` để các nơi gọi cũ
        không await (và discord.py) vẫn kịp dừng worker/cancel task ngay lập tức.
        """
        self._closing = True
        pending = getattr(self, "_stats_pending", None)
        if pending is not None:
            try:
                pending.set()
            except Exception:
                pass
        task = getattr(self, "_flush_task", None)
        if task is not None and not task.done():
            if getattr(self, "_flush_in_batch", False):
                # Không hủy giữa lúc đang ghi DB: chờ bộ đếm hiện tại commit xong.
                return self._finish_unload(task)
            task.cancel()
        inflight = getattr(self, "_inflight", None)
        if inflight:
            for key, count in list(inflight.items()):
                self._stat_buffer[key] = self._stat_buffer.get(key, 0) + count
            self._inflight = None
        drain_task = taskbag.spawn(self._final_drain(task))
        if drain_task is None:
            return None
        return self._await_drain(drain_task)

    async def _finish_unload(self, task):
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        inflight = getattr(self, "_inflight", None)
        if inflight:
            for key, count in list(inflight.items()):
                self._stat_buffer[key] = self._stat_buffer.get(key, 0) + count
            self._inflight = None
        await self._force_flush()

    async def _final_drain(self, task):
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        await self._force_flush()

    async def _await_drain(self, drain_task):
        try:
            await drain_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def _flush_stats(self):
        """Gom stats và ghi vào DB mỗi 60 giây thay vì mỗi event.

        60s (thay vì 30s): giảm một nửa số lần ghi DB trên Termux; buffer vẫn
        được ghi ngay khi bot tắt (xem _force_flush trong cog_unload).
        """
        await self.bot.wait_until_ready()
        next_flush = time.monotonic() + 60
        while not self.bot.is_closed() and not getattr(self, "_closing", False):
            # No timer while empty. Retain the old 60s slots across idle gaps,
            # rather than delaying the first event by a fresh full minute.
            if not self._stat_buffer:
                if getattr(self, "_closing", False):
                    break
                await self._stats_pending.wait()
                if getattr(self, "_closing", False):
                    break
            now = time.monotonic()
            if now > next_flush:
                next_flush += math.ceil((now - next_flush) / 60) * 60
            await asyncio.sleep(max(0, next_flush - now))
            self._stats_pending.clear()
            if getattr(self, "_closing", False):
                break
            if not self._stat_buffer:
                continue
            buffer = self._stat_buffer.copy()
            self._stat_buffer.clear()
            self._inflight = dict(buffer)
            self._flush_in_batch = True
            try:
                for key, count in buffer.items():
                    guild_id, stat_type, stat_key = key
                    try:
                        await async_increment_stat(guild_id, stat_type, stat_key, count)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        print(f"[Stats] Flush error: {e}")
                    # Success hoặc lỗi thường đều coi như đã xử lý xong khóa này;
                    # Cancelled ở trên thì giữ lại để lần ghi cuối thu hồi.
                    self._inflight.pop(key, None)
            finally:
                self._flush_in_batch = False
            next_flush = time.monotonic() + 60

    async def _force_flush(self):
        """Flush khẩn cấp khi cog bị unload."""
        buffer = self._stat_buffer.copy()
        self._stat_buffer.clear()
        for (guild_id, stat_type, stat_key), count in buffer.items():
            try:
                await async_increment_stat(guild_id, stat_type, stat_key, count)
            except Exception as e:
                print(f"[Stats] Force flush error: {e}")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return
            
        guild_id = str(message.guild.id)
        channel_id = str(message.channel.id)

        key_total = (guild_id, "message", "total")
        key_channel = (guild_id, "channel_message", channel_id)

        self._stat_buffer[key_total] = self._stat_buffer.get(key_total, 0) + 1
        self._stat_buffer[key_channel] = self._stat_buffer.get(key_channel, 0) + 1
        self._stats_pending.set()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild_id = str(member.guild.id)
        key = (guild_id, "member", "join")
        self._stat_buffer[key] = self._stat_buffer.get(key, 0) + 1
        self._stats_pending.set()

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        guild_id = str(member.guild.id)
        key = (guild_id, "member", "leave")
        self._stat_buffer[key] = self._stat_buffer.get(key, 0) + 1
        self._stats_pending.set()

    @staticmethod
    def _classify(action_type: str, keys: set, legacy: dict) -> str:
        """Ưu tiên KEY ổn định ("warn"/"timeout"/"open"/"close").

        Các bản automod/ticket cũ dispatch chuỗi đã dịch ("Cảnh báo", "Timeout 5 phút",
        "禁言", "Mở", ...) nên vẫn chấp nhận chúng làm fallback để biểu đồ không mất
        dữ liệu trong giai đoạn chuyển tiếp.
        """
        text = str(action_type or "")
        low = text.strip().lower()
        if low in keys:
            return low
        for label, needles in legacy.items():
            if any(n.lower() in low for n in needles):
                return label
        return "other"

    @commands.Cog.listener()
    async def on_automod_action(self, guild: discord.Guild, user: discord.Member, action_type: str, reason: str, jump_url: str = None):
        guild_id = str(guild.id)
        action_label = self._classify(
            action_type,
            {"warn", "timeout"},
            {
                "warn": ["cảnh báo", "warn"],
                "timeout": ["timeout", "aislamiento", "castigo", "exclusion", "禁言", "timeout"],
            },
        )
        key = (guild_id, "automod", action_label)
        self._stat_buffer[key] = self._stat_buffer.get(key, 0) + 1
        self._stats_pending.set()

    @commands.Cog.listener()
    async def on_ticket_action(self, guild: discord.Guild, user: discord.Member, action_type: str, ticket_name: str):
        guild_id = str(guild.id)
        action_label = self._classify(
            action_type,
            {"open", "close"},
            {
                "open": ["mở", "open", "created"],
                "close": ["đóng", "close", "deleted"],
            },
        )
        key = (guild_id, "ticket", action_label)
        self._stat_buffer[key] = self._stat_buffer.get(key, 0) + 1
        self._stats_pending.set()

async def setup(bot: commands.Bot):
    await bot.add_cog(Stats(bot))

