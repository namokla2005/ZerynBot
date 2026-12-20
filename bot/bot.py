"""
bot.py — Discord Bot v2 entry point.
Uses discord.py app_commands (slash commands) as primary interface.
"""
import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone

# Add v2/ and bot/ to path so we can import shared modules and cogs
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from logging.handlers import RotatingFileHandler

import discord
from discord.ext import commands

import config
from database import init_db
from i18n import tr
import taskbag


async def _gs(guild):
    """Guild settings cho thong diep cooldown — None khi khong co guild (DM), luc do
    `tr()` tu roi ve ngon ngu nen. Import local de tranh vong tron database <-> bot."""
    if guild is None:
        return None
    from database import async_get_guild_settings
    return await async_get_guild_settings(str(guild.id))

# ─── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("BotV2")

try:
    log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "bot.log")
    file_handler = RotatingFileHandler(
        log_file, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8"
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    logger.addHandler(file_handler)
except Exception as exc:
    sys.stderr.write(f"Failed to setup RotatingFileHandler: {exc}\n")


class DiscordWebhookHandler(logging.Handler):
    """Sends ERROR and CRITICAL logs to a Discord Webhook (Non-blocking)."""

    def __init__(self, webhook_url: str):
        super().__init__(level=logging.ERROR)
        self.webhook_url = webhook_url
        self.last_sent = 0.0

    def emit(self, record: logging.LogRecord):
        # Rate limit sending to webhook (1 message per 5 seconds max)
        now = time.time()
        if now - self.last_sent < 5.0:
            return
        self.last_sent = now
        threading.Thread(target=self._send, args=(record,), daemon=True).start()

    def _send(self, record: logging.LogRecord):
        import requests
        try:
            log_entry = self.format(record)
            # Truncate if too long (keep the bottom error traceback tail)
            if len(log_entry) > 3900:
                log_entry = "... (truncated)\n" + log_entry[-3900:]

            embed = {
                "title": f"🚨 Bot Error: {record.levelname}",
                "description": f"```py\n{log_entry}\n```",
                "color": 0xED4245 if record.levelno >= logging.ERROR else 0xFEE75C,
                "footer": {"text": f"File: {record.filename} | Line: {record.lineno}"},
            }

            payload = {"embeds": [embed]}
            requests.post(self.webhook_url, json=payload, timeout=5)
        except Exception:
            pass  # Silently fail if webhook is invalid or network error


# ─── Opus Library Discovery (Termux / Linux / Windows / macOS) ───────────────
def load_opus_library() -> bool:
    """Tự động phát hiện và nạp libopus cho Termux, Linux, Windows, macOS."""
    if discord.opus.is_loaded():
        return True

    opus_candidates = [
        # 1. Android Termux
        "/data/data/com.termux/files/usr/lib/libopus.so",
        "/data/data/com.termux/files/usr/lib/libopus.so.0",
        "/data/data/com.termux/files/usr/lib/libopus.so.0.8.0",
        # 2. Linux chuẩn & ARM Linux
        "libopus.so.0",
        "libopus.so",
        "/usr/lib/libopus.so.0",
        "/usr/lib/libopus.so",
        "/usr/lib/aarch64-linux-gnu/libopus.so.0",
        "/usr/lib/aarch64-linux-gnu/libopus.so",
        "/usr/lib/x86_64-linux-gnu/libopus.so.0",
        "/usr/lib/x86_64-linux-gnu/libopus.so",
        "/usr/lib/arm-linux-gnueabihf/libopus.so.0",
        "/usr/local/lib/libopus.so.0",
        "/usr/local/lib/libopus.so",
        # 3. macOS
        "/opt/homebrew/lib/libopus.dylib",
        "/usr/local/lib/libopus.dylib",
        "libopus.dylib",
        # 4. Windows
        "libopus-0.x86_64.dll",
        "libopus-0.x86.dll",
        "opus.dll",
    ]

    for candidate in opus_candidates:
        try:
            discord.opus.load_opus(candidate)
            if discord.opus.is_loaded():
                logger.info(f"[Opus] Loaded Opus library successfully from: {candidate}")
                return True
        except Exception:
            logger.debug("[Opus] Candidate load failed: %s", candidate)
            continue

    try:
        import ctypes.util
        lib = ctypes.util.find_library("opus")
        if lib:
            discord.opus.load_opus(lib)
            if discord.opus.is_loaded():
                logger.info(f"[Opus] Loaded Opus library via ctypes: {lib}")
                return True
    except Exception:
        pass

    logger.warning("[Opus] libopus not found. Voice playback may require libopus installed (e.g. 'pkg install libopus' on Termux).")
    return False

load_opus_library()

# ─── Intents ───────────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.presences = True


# ─── Bot class ─────────────────────────────────────────────────────────────────
class BotV2(commands.Bot):
    def __init__(self):
        super().__init__(
            # P0: chỉ nhận tiền tố @mention. Trước đây dùng "/" nên mọi lệnh hybrid
            # gọi được bằng tin nhắn thường ("/verify disable") — đường đi vòng qua
            # `app_commands.default_permissions` (Discord chỉ chặn ở tầng slash UI).
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            case_insensitive=True,
        )

        # Rate limit state
        self.last_used = defaultdict(float)
        self.start_time = time.time()

    async def _cleanup_cooldowns(self):
        """Dọn entry cooldown cũ hơn 60 giây mỗi 5 phút."""
        while not self.is_closed():
            await asyncio.sleep(300)
            now = time.time()
            expired = [uid for uid, t in self.last_used.items() if now - t > 60]
            for uid in expired:
                del self.last_used[uid]
            if expired:
                logger.debug(f"[Cooldown] Cleaned {len(expired)} expired entries")

    # ─── Health-check (Lớp 1: tự phát hiện & thoát khi offline lâu) ─────────────
    # Bot ghi data/health.json để dashboard trả /health. Khi bot offline quá
    # OFFLINE_THRESHOLD giây, _offline_watchdog_task sẽ close() cho watchdog
    # bên ngoài restart → bot tự online lại sau mất mạng.
    HEALTH_FILE = os.environ.get("ZERYN_HEALTH_FILE") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "health.json"
    )
    OFFLINE_THRESHOLD = 5 * 60  # 5 phút: đủ thời gian cho wifi khôi phục tạm thời

    def _write_health_sync(self, online: bool):
        """Ghi health.json dạng atomic (chạy trong executor để không block loop)."""
        try:
            os.makedirs(os.path.dirname(self.HEALTH_FILE), exist_ok=True)
            now_iso = datetime.now(timezone.utc).isoformat()
            data = {
                "online": online,
                "last_ready": getattr(self, "_last_ready_iso", now_iso if online else None),
                "last_change": now_iso,
                "pid": os.getpid(),
            }
            tmp = self.HEALTH_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp, self.HEALTH_FILE)  # atomic trên cùng filesystem
        except Exception as e:
            logger.debug(f"[Health] write failed: {e}")

    async def _write_health(self, online: bool):
        """Wrapper async: đẩy ghi file sang thread pool."""
        if online:
            self._last_ready_iso = datetime.now(timezone.utc).isoformat()
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._write_health_sync, online)

    async def on_disconnect(self):
        """discord.py gọi khi mất kết nối gateway. Ghi offline ngay."""
        logger.warning("⚠️  Mất kết nối Discord gateway (on_disconnect).")
        await self._write_health(False)

    async def on_resumed(self):
        """discord.py gọi khi reconnect thành công (không qua on_ready)."""
        logger.info("🔄  Đã kết nối lại Discord (on_resumed).")
        await self._write_health(True)

    async def _offline_watchdog_task(self):
        """Kiểm tra mỗi 60s: nếu bot chưa ready quá OFFLINE_THRESHOLD giây → close().

        Khi close(), process exit != 0 → watchdog bên ngoài thấy và restart.
        Đây là cơ chế tự cứu khi discord.py reconnect thất bại vĩnh viễn.
        KHÔNG dùng before_loop/wait_until_ready vì mục đích chính là phát hiện khi chưa ready.
        """
        disconnected_at = None
        while not self.is_closed():
            await asyncio.sleep(60)
            # HEARTBEAT: `last_change` trước đây chỉ đổi khi mất/reconnect kết nối, nên
            # một bot có event loop bị block (AI gọi SQLite đồng bộ, ffmpeg treo) vẫn trả
            # /health = 200 mãi mãi và watchdog không bao giờ hành động. Ghi lại mỗi 60s
            # để /health phân biệt được "đang sống" với "treo từ lâu".
            # Gọi thẳng _write_health_sync (không qua wrapper) để không ghi đè
            # _last_ready_iso — thời điểm ready thật vẫn phải còn nguyên nghĩa.
            if self.is_ready():
                try:
                    loop = asyncio.get_running_loop()
                    await loop.run_in_executor(None, self._write_health_sync, True)
                except Exception as hb_err:
                    logger.debug(f"[Health] heartbeat lỗi: {hb_err}")
                disconnected_at = None  # reset khi đang khỏe
                continue
            # Chưa ready / đang offline
            if disconnected_at is None:
                disconnected_at = time.time()
                logger.warning("[Health] Bot chưa ready — bắt đầu đếm thời gian offline.")
            else:
                elapsed = time.time() - disconnected_at
                logger.warning(
                    f"[Health] Bot offline đã {int(elapsed)}s / {self.OFFLINE_THRESHOLD}s"
                )
                if elapsed >= self.OFFLINE_THRESHOLD:
                    logger.error(
                        f"[Health] Bot offline quá {self.OFFLINE_THRESHOLD}s — "
                        f"tự close() để watchdog restart."
                    )
                    await self._write_health(False)
                    try:
                        await self.close()
                    except Exception as e:
                        logger.error(f"[Health] close() error: {e}")
                    return

    async def setup_hook(self):
        """Load all cogs, then sync slash commands if --sync flag is passed."""

        # ─── Health-check init: bot đang starting → ghi offline ──
        await self._write_health(False)
        # Khởi động task nội bộ phát hiện offline lâu
        self._health_task = asyncio.create_task(self._offline_watchdog_task())
        # ─────────────────────────────────────────────────────────

        # ─── Global Cooldown Check ──────────────────────────────
        async def global_cooldown_check(interaction: discord.Interaction) -> bool:
            # Bypass for bot owner
            if interaction.user.id == config.BOT_OWNER_ID:
                return True

            now = time.time()
            user_id = interaction.user.id
            if now - self.last_used[user_id] < config.GLOBAL_COOLDOWN:
                remaining = int(config.GLOBAL_COOLDOWN - (now - self.last_used[user_id]))
                await interaction.response.send_message(
                    tr(await _gs(interaction.guild), "bot.cooldown_wait", remaining=remaining), ephemeral=True
                )
                return False

            self.last_used[user_id] = now
            return True

        self.tree.interaction_check = global_cooldown_check
        self.tree.on_error = self.on_app_command_error

        # ─── Global Cooldown cho đường PREFIX (@Bot <lệnh>) ─────
        # Trước đây chỉ slash bị giới hạn 3s; thêm check này để 2 đường có cùng
        # luật. `bot.can_run` cũng được hybrid gọi trên đường slash (với baton
        # Context) nên phải bỏ qua khi ctx.interaction is not None, nếu không sẽ
        # tự chặn chính lệnh slash vừa được tree.interaction_check cho phép.
        async def prefix_cooldown_check(ctx: commands.Context) -> bool:
            if ctx.author.id == config.BOT_OWNER_ID:
                return True
            if getattr(ctx, "interaction", None) is not None:
                return True  # đã được tree.interaction_check xử lý

            now = time.time()
            user_id = ctx.author.id
            elapsed = now - self.last_used[user_id]
            if elapsed < config.GLOBAL_COOLDOWN:
                remaining = int(config.GLOBAL_COOLDOWN - elapsed)
                try:
                    await ctx.send(
                        tr(await _gs(ctx.guild), "bot.cooldown_wait", remaining=remaining),
                        delete_after=5,
                    )
                except Exception:
                    pass
                return False

            self.last_used[user_id] = now
            return True

        self.add_check(prefix_cooldown_check)
        # ────────────────────────────────────────────────────────

        cogs_dir = os.path.join(os.path.dirname(__file__), "cogs")
        for filename in os.listdir(cogs_dir):
            if filename.endswith(".py") and not filename.startswith("_"):
                ext = f"cogs.{filename[:-3]}"
                try:
                    await self.load_extension(ext)
                    logger.info(f"✅  Loaded: {ext}")
                except Exception as exc:
                    logger.error(f"❌  Failed {ext}: {exc}")

        # ─── Đồng bộ Slash Commands (chỉ khi thật cần) ─────────────
        # Sync global mỗi lần khởi động là request nặng + dễ bị Discord rate-limit,
        # mà watchdog có thể restart vài lần/ngày. Ta băm tập lệnh hiện tại và chỉ
        # sync khi fingerprint THAY ĐỔI (thêm/xoá/sửa lệnh), hoặc khi chạy
        # `python main.py --sync` (ép buộc), hoặc khi chưa có fingerprint trong DB.
        try:
            force_sync = any(str(a).lower() in ("--sync", "sync") for a in sys.argv[1:])
            fingerprint = self._commands_fingerprint()
            stored = await self._get_stored_sync_fingerprint()
            need_sync = force_sync or stored != fingerprint

            # Dev guild luôn sync tức thì (không tốn rate-limit) để test nhanh.
            # Lỗi sync dev guild (bot đã rời guild thử nghiệm, DEV_GUILD_ID cũ...)
            # phải được xử lý RIÊNG, không được chặn nhánh sync toàn cục bên dưới.
            if config.DEV_GUILD_ID:
                try:
                    guild_obj = discord.Object(id=config.DEV_GUILD_ID)
                    self.tree.copy_global_to(guild=guild_obj)
                    synced_dev = await self.tree.sync(guild=guild_obj)
                    logger.info(f"⚡  Synced {len(synced_dev)} commands to dev guild (instant)")
                except Exception as exc:
                    logger.warning(
                        f"⚠️  Dev guild sync failed (DEV_GUILD_ID={config.DEV_GUILD_ID}); "
                        f"continuing with global sync: {exc}"
                    )

            if need_sync:
                synced_global = await self.tree.sync()
                # Chỉ lưu fingerprint sau khi sync toàn cục thành công, để lần khởi
                # động sau vẫn thử lại nếu Discord từ chối.
                await self._store_sync_fingerprint(fingerprint)
                reason = "ép buộc (--sync)" if force_sync else "phát hiện lệnh thay đổi"
                logger.info(
                    f"🌐  Synced {len(synced_global)} slash commands globally ({reason})."
                )
            else:
                logger.info(
                    "🌐  Bỏ qua sync global: tập lệnh không đổi so với lần trước "
                    "(dùng `python main.py --sync` để ép buộc)."
                )
        except Exception as exc:
            logger.error(f"❌  Failed to sync slash commands on startup: {exc}")

    def _commands_fingerprint(self) -> str:
        """Băm cấu trúc tập lệnh slash hiện tại (tên/params/lựa chọn)."""
        try:
            payload = [
                cmd.to_dict(self.tree) for cmd in sorted(self.tree.get_commands(), key=lambda c: c.name)
            ]
            blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        except Exception as exc:
            logger.debug(f"[Sync] fingerprint build error: {exc}")
            blob = ""
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    async def _get_stored_sync_fingerprint(self) -> str:
        """Đọc fingerprint đã lưu (chạy DB sync trong thread pool)."""
        def _read():
            try:
                from database import get_global_setting
                return get_global_setting("cmd_sync_fingerprint") or ""
            except Exception as exc:
                logger.debug(f"[Sync] read fingerprint error: {exc}")
                return ""
        return await asyncio.get_running_loop().run_in_executor(None, _read)

    async def _store_sync_fingerprint(self, fingerprint: str) -> None:
        """Lưu fingerprint mới (chạy DB sync trong thread pool)."""
        def _write():
            try:
                from database import set_global_setting
                set_global_setting("cmd_sync_fingerprint", fingerprint)
            except Exception as exc:
                logger.debug(f"[Sync] store fingerprint error: {exc}")
        await asyncio.get_running_loop().run_in_executor(None, _write)

    async def on_ready(self):
        if not hasattr(self, "_ready_once"):
            self._ready_once = True
            self._cleanup_task = asyncio.create_task(self._cleanup_cooldowns())
            logger.info("─" * 55)
            logger.info(f"✅  Online: {self.user} (ID: {self.user.id})")
            logger.info(f"🌐  Servers: {len(self.guilds)}")
            logger.info(f"📊  Dashboard: {config.DASHBOARD_URL}")
            logger.info("─" * 55)

        total_members = sum((g.member_count or 0) for g in self.guilds)
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching,
                name=f"/help | {len(self.guilds)} server(s) | {total_members} member(s)",
            )
        )
        logger.info(f"🔄  Ready/Reconnected: {self.user} | {len(self.guilds)} servers")
        await self._write_health(True)  # Health-check: bot đã online

    async def on_command_error(self, ctx: commands.Context, error: Exception):
        if isinstance(error, commands.CommandNotFound):
            return

        # Lệnh hybrid gọi bằng slash: lỗi check bị discord.py bọc trong
        # `HybridCommandError` (xem hybrid.py::HybridAppCommand._invoke_with_namespace)
        # nên phải bóc lớp vỏ để xử lý như check lỗi bình thường.
        if isinstance(error, commands.HybridCommandError):
            inner = getattr(error, "original", None) or error.__cause__
            if isinstance(inner, (commands.CheckFailure, discord.app_commands.CheckFailure)):
                error = inner

        s = {}
        if ctx.guild:
            try:
                from database import async_get_guild_settings
                s = await async_get_guild_settings(str(ctx.guild.id))
            except Exception:
                pass

        if isinstance(error, commands.MissingPermissions):
            msg = tr(s, "common.no_permission")
            return await ctx.send(msg, ephemeral=True)
        elif isinstance(error, commands.BotMissingPermissions):
            msg = tr(s, "common.bot_missing_permission")
            return await ctx.send(msg, ephemeral=True)
        elif isinstance(error, (commands.CheckFailure, discord.app_commands.CheckFailure)):
            # P0 FIX: trước đây `return` im lặng → người dùng chỉ thấy "interaction
            # failed". Giờ gửi rõ lý do từ chối (ephemeral cho đường slash).
            msg = self._check_failure_message(str(error), s)
            try:
                await ctx.send(msg, ephemeral=True)
            except Exception as e:
                logger.debug(f"Failed to send check failure message: {e}")
            return

        logger.error(f"Command error in {ctx.command}: {error}", exc_info=error)

    @staticmethod
    def _check_failure_message(raw: str, s: dict) -> str:
        """Lấy thông báo từ chối: dùng message của check, fallback về i18n."""
        if not raw or "check functions for command" in raw:
            return tr(s, "common.no_permission")
        return raw

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError
    ):
        s = {}
        if interaction.guild:
            try:
                from database import async_get_guild_settings
                s = await async_get_guild_settings(str(interaction.guild.id))
            except Exception:
                pass

        msg = tr(s, "common.error_occurred")
        if isinstance(error, discord.app_commands.MissingPermissions):
            msg = tr(s, "common.no_permission")
        elif isinstance(error, discord.app_commands.BotMissingPermissions):
            msg = tr(s, "common.bot_missing_permission")
        elif isinstance(error, discord.app_commands.CheckFailure):
            # P0 FIX: không "return" im lặng nữa — người dùng phải biết vì sao bị chặn.
            msg = self._check_failure_message(str(error), s)

        embed = discord.Embed(description=msg, color=config.COLOR_ERROR)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
        except Exception as e:
            logger.debug(f"Failed to send error embed: {e}")

        if isinstance(error, discord.app_commands.CheckFailure):
            # Bị chặn quyền là chuyện bình thường — không log ở mức ERROR.
            logger.info(f"App command denied: {interaction.command} | {error}")
            return
        logger.error(f"App command error: {error}", exc_info=error)

    async def on_interaction(self, interaction: discord.Interaction):
        """Ghi nhận sự kiện khi người dùng gọi slash command vào activity_logs."""
        if interaction.type == discord.InteractionType.application_command:
            try:
                from database import async_log_activity
                cmd_data = interaction.data or {}
                cmd_name = f"/{cmd_data.get('name', 'command')}"
                guild_id = str(interaction.guild_id) if interaction.guild_id else None
                guild_name = interaction.guild.name if interaction.guild else None
                user_id = str(interaction.user.id)
                user_name = interaction.user.display_name or str(interaction.user)
                avatar_url = str(interaction.user.display_avatar.url) if interaction.user.display_avatar else None
                channel_name = getattr(interaction.channel, "name", None)

                taskbag.spawn(async_log_activity(
                    action=cmd_name,
                    event_type="command",
                    guild_id=guild_id,
                    guild_name=guild_name,
                    user_id=user_id,
                    user_name=user_name,
                    avatar_url=avatar_url,
                    channel_name=channel_name,
                    details=f"#{channel_name}" if channel_name else None,
                ))
            except Exception as e:
                logger.debug(f"[Bot] on_interaction log error: {e}")

    async def on_command_completion(self, ctx: commands.Context):
        """Ghi nhận lệnh prefix nếu có vào activity_logs."""
        try:
            from database import async_log_activity
            cmd_name = f"{ctx.prefix or '/'}{ctx.command.qualified_name}"
            guild_id = str(ctx.guild.id) if ctx.guild else None
            guild_name = ctx.guild.name if ctx.guild else None
            user_id = str(ctx.author.id)
            user_name = ctx.author.display_name or str(ctx.author)
            avatar_url = str(ctx.author.display_avatar.url) if ctx.author.display_avatar else None
            channel_name = getattr(ctx.channel, "name", None)

            taskbag.spawn(async_log_activity(
                action=cmd_name,
                event_type="command",
                guild_id=guild_id,
                guild_name=guild_name,
                user_id=user_id,
                user_name=user_name,
                avatar_url=avatar_url,
                channel_name=channel_name,
                details=f"#{channel_name}" if channel_name else None,
            ))
        except Exception as e:
            logger.debug(f"[Bot] on_command_completion log error: {e}")


bot = BotV2()

# ─── Main ──────────────────────────────────────────────────────────────────────
async def main():
    if not config.TOKEN:
        logger.error("❌  DISCORD_TOKEN missing! Set it in .env")
        return

    init_db()
    logger.info("✅  Database ready")

    # Ghi file bot.pid ngay khi khởi động
    try:
        pid_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "bot.pid")
        os.makedirs(os.path.dirname(pid_file), exist_ok=True)
        with open(pid_file, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

    # ─── Self-Diagnostic Tester ─────────────────────────────
    # KHÔNG abort khi self-test đỏ: máy chạy ở nhà (Termux, không có màn hình/keyboard)
    # nên một suite fail vì transient (mạng vừa reconnect, WAL đang bận) mà chặn boot
    # thì phải với tới tận nơi mới cứu được. Thay vào đó nâng lên ERROR + bản webhook đỏ
    # gửi về kênh log (SystemTester tự gửi embed traceback), để chủ bot biết và xử.
    try:
        from tester import SystemTester
        test_passed = await SystemTester.run_all_tests()
        if not test_passed:
            logger.error(
                "❌  Self-Diagnostic Test ĐỠ — bot vẫn boot nhưng CÓ LỖI CHỨC NĂNG THẬT. "
                "Xem embed đỏ vừa gửi về kênh log để biết suite nào/traceback đầy đủ."
            )
    except Exception as e:
        logger.error(f"❌  Self-Diagnostic Test crash trước khi kịp báo cáo: {e}", exc_info=True)
    # ────────────────────────────────────────────────────────

    if config.WEBHOOK_LOG_URL:
        webhook_handler = DiscordWebhookHandler(config.WEBHOOK_LOG_URL)
        webhook_handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(webhook_handler)
        logger.info("✅  Webhook logging enabled")

    loop = asyncio.get_running_loop()
    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                loop.add_signal_handler(sig, lambda: asyncio.create_task(bot.close()))
            except (NotImplementedError, RuntimeError):
                pass

    try:
        async with bot:
            await bot.start(config.TOKEN)
    finally:
        try:
            if os.path.exists(pid_file):
                os.remove(pid_file)
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
