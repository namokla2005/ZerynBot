import asyncio
import io
import logging
import re
import time
import datetime
import traceback
from urllib.parse import urlparse

import aiohttp
import discord
from discord.ext import commands
import config
from database import async_get_logger_settings, async_is_module_enabled, async_get_guild_settings
from i18n import tr
try:
    from emojis import e, embed_title, clean_title
except (ImportError, ModuleNotFoundError):
    from bot.emojis import e, embed_title, clean_title

COLOR_CREATE = 0x57F287
COLOR_DELETE = 0xED4245
COLOR_UPDATE = 0xFEE75C
COLOR_JOIN = 0x57F287
COLOR_LEAVE = 0xED4245
COLOR_MOD = 0xEB459E
COLOR_INFO = 0x3498DB


# ─── Hiển thị media của tin nhắn bị xóa ────────────────────────────────────────
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif"}
_ATTACHMENT_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
_MAX_IMAGE_BYTES = 5 * 1024 * 1024      # 5 MB/ảnh — dưới hạn upload 10 MB của Discord
_MAX_IMAGE_FILES = 4                    # tối đa 4 ảnh được tải lại vào kênh log
_MAX_ATTACHMENT_LINES = 10
_FETCH_TIMEOUT = 8.0
# Giới hạn số ảnh tải đồng thời toàn cục (back-pressure): mỗi lúc tối đa 2 ảnh,
# tránh 4 × 5 MB spike RAM khi có nhiều tin nhắn bị xóa cùng lúc (raid/wave).
_MEDIA_SEMAPHORE = asyncio.Semaphore(2)
_MEDIA_SESSION: "aiohttp.ClientSession | None" = None
log = logging.getLogger(__name__)


async def _get_media_session() -> aiohttp.ClientSession:
    """ClientSession aiohttp dùng chung cho việc tải ảnh log (tạo lazy, tự tạo lại
    nếu đã đóng hoặc event loop đổi) — không mở session mới mỗi sự kiện xóa tin nhắn."""
    global _MEDIA_SESSION
    loop = asyncio.get_running_loop()
    sess = _MEDIA_SESSION
    if sess is not None and not sess.closed:
        if getattr(sess, "loop", None) is loop:
            return sess
        # Event loop cũ đã đổi → đóng session cũ trên loop của nó (tránh leak TCP/FD).
        try:
            old_loop = getattr(sess, "loop", None)
            if old_loop is not None and not old_loop.is_closed():
                old_loop.create_task(sess.close())
        except Exception as exc:
            log.debug("[Logger] đóng media session cũ lỗi: %s", exc)
    _MEDIA_SESSION = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_FETCH_TIMEOUT))
    return _MEDIA_SESSION


def _is_image_attachment(att) -> bool:
    ctype = str(getattr(att, "content_type", "") or "").lower()
    if ctype.startswith("image/"):
        return True
    return str(getattr(att, "filename", "") or "").lower().endswith(tuple(_IMAGE_EXTS))


def _format_size(size) -> str:
    try:
        n = float(size)
    except (TypeError, ValueError):
        return "?"
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KB", "MB", "GB"):
        n /= 1024.0
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
    return f"{int(n)} B"


def _safe_filename(name, fallback: str = "image") -> str:
    """Tên tệp an toàn để upload lại (bỏ đường dẫn/ký tự điều khiển, giới hạn dài)."""
    base = str(name or "").replace("\\", "/").split("/")[-1]
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip() or fallback
    if len(base) > 80:
        stem, dot, ext = base.rpartition(".")
        base = (stem[: 80 - len(ext) - 1] + dot + ext) if dot else base[:80]
    return base


def _attachment_preview_url(att):
    """URL ảnh dùng cho embed.set_image (chỉ nhận CDN Discord, https)."""
    for attr in ("proxy_url", "url"):
        url = getattr(att, attr, None)
        if not url:
            continue
        p = urlparse(str(url))
        if p.scheme == "https" and p.hostname in _ATTACHMENT_HOSTS:
            return str(url)
    return None


def _format_attachment_lines(attachments, s) -> str:
    lines = []
    for att in attachments[:_MAX_ATTACHMENT_LINES]:
        name = _safe_filename(getattr(att, "filename", None))
        size = _format_size(getattr(att, "size", 0))
        url = getattr(att, "url", None)
        lines.append(f"[{name}]({url}) • {size}" if url else f"{name} • {size}")
    extra = len(attachments) - _MAX_ATTACHMENT_LINES
    if extra > 0:
        lines.append(tr(s, "logger.attachments_more", n=extra))
    return "\n".join(lines)[:1024] or tr(s, "logger.no_content")


def _format_embeds(embeds) -> str:
    lines = []
    for i, em in enumerate(embeds[:5], 1):
        title = str(getattr(em, "title", "") or "").strip()
        desc = str(getattr(em, "description", "") or "").strip()
        url = str(getattr(em, "url", "") or "").strip()
        text = title or desc or url
        if title and desc:
            text = f"{title} — {desc}"
        if not text:
            img = getattr(getattr(em, "image", None), "url", None)
            text = str(img or f"Embed #{i}")
        lines.append(f"{i}. {text}")
    return "\n".join(lines)[:1024]


async def _download_one(session, att):
    """Tải ảnh đính kèm (chỉ host CDN Discord, https, có giới hạn dung lượng)."""
    url = getattr(att, "url", None) or getattr(att, "proxy_url", None)
    if not url:
        return None
    parsed = urlparse(str(url))
    if parsed.scheme != "https" or parsed.hostname not in _ATTACHMENT_HOSTS:
        return None
    try:
        async with session.get(str(url)) as resp:
            if resp.status != 200:
                return None
            # Chặn sớm theo Content-Length; read(n) chỉ đọc tối đa n+1 byte
            # (không nạp cả stream khổng lồ vào RAM).
            clen = resp.headers.get("Content-Length") if getattr(resp, "headers", None) is not None else None
            if clen and str(clen).isdigit() and int(clen) > _MAX_IMAGE_BYTES:
                return None
            data = await resp.content.read(_MAX_IMAGE_BYTES + 1)
        if not data or len(data) > _MAX_IMAGE_BYTES:
            return None
        return data
    except Exception as exc:
        log.debug("[Logger] tải ảnh lỗi (%s): %s", _safe_filename(getattr(att, "filename", None)), exc)
        return None


async def _download_images(attachments):
    """Tải song song tối đa _MAX_IMAGE_FILES ảnh (semaphore toàn cục = 2);
    trả [(attachment, bytes), ...]. Lỗi từng ảnh được log ở mức debug, không chặn ảnh khác."""
    if not attachments:
        return []
    atts = attachments[:_MAX_IMAGE_FILES]
    try:
        session = await _get_media_session()
    except Exception as exc:
        log.warning("[Logger] không mở được session tải ảnh: %s", exc)
        return []

    async def _limited(att):
        async with _MEDIA_SEMAPHORE:
            return await _download_one(session, att)

    results = await asyncio.gather(*(_limited(att) for att in atts), return_exceptions=True)
    out = []
    for att, data in zip(atts, results):
        if isinstance(data, BaseException):
            log.debug("[Logger] tải ảnh lỗi (%s): %s", _safe_filename(getattr(att, "filename", None)), data)
        elif isinstance(data, (bytes, bytearray)) and data:
            out.append((att, bytes(data)))
    return out


async def _build_deleted_log(message: discord.Message, s):
    """Dựng embed log xóa tin nhắn + danh sách file ảnh tải lại được.

    Trả về (embed, files). Không bao giờ raise vì lỗi tải ảnh.
    """
    content = (message.content or "").strip()
    attachments = list(message.attachments or [])
    stickers = list(getattr(message, "stickers", None) or [])
    msg_embeds = list(message.embeds or [])

    embed = discord.Embed(
        title=embed_title("zb_logger", tr(s, "logger.msg_del_title")),
        description=tr(s, "logger.msg_del_desc", user=message.author.mention, channel=message.channel.mention),
        color=COLOR_DELETE,
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    embed.set_author(name=f"{message.author.name} ({message.author.id})", icon_url=message.author.display_avatar.url)
    embed.set_footer(text=f"Message ID: {message.id}")

    # Nội dung chữ: có chữ → hiện chữ; không chữ nhưng có media → ghi rõ là media-only
    # (trước đây luôn hiện "Không có nội dung" dù tin nhắn chỉ có ảnh/embed).
    if content:
        embed.add_field(name=tr(s, "logger.content"), value=content[:1024], inline=False)
    elif attachments or stickers or msg_embeds:
        embed.add_field(name=tr(s, "logger.content"), value=tr(s, "logger.content_media_only"), inline=False)
    else:
        embed.add_field(name=tr(s, "logger.content"), value=tr(s, "logger.no_content"), inline=False)

    if attachments:
        embed.add_field(
            name=tr(s, "logger.attachments"),
            value=_format_attachment_lines(attachments, s),
            inline=False,
        )
    if stickers:
        st_text = ", ".join(
            str(getattr(st, "name", "") or getattr(st, "id", "sticker")) for st in stickers
        )[:1024]
        embed.add_field(name=tr(s, "logger.stickers"), value=st_text, inline=False)
    if msg_embeds:
        embed.add_field(name=tr(s, "logger.embeds"), value=_format_embeds(msg_embeds), inline=False)

    files = []
    image_atts = [a for a in attachments if _is_image_attachment(a)]
    if image_atts:
        downloaded = await _download_images(image_atts)
        for att, data in downloaded:
            try:
                files.append(discord.File(io.BytesIO(data), filename=_safe_filename(getattr(att, "filename", None))))
            except Exception:
                pass

    if not files:
        # Không tải lại được (hoặc không phải ảnh) → vẫn cho hiện preview ảnh đầu tiên
        # bằng URL CDN (embed image) để xem được ngay trong log.
        if image_atts:
            url = _attachment_preview_url(image_atts[0])
            if url:
                embed.set_image(url=url)
        if not embed.image.url:
            for em in msg_embeds:
                img = getattr(getattr(em, "image", None), "url", None)
                if img and str(img).startswith("https://"):
                    embed.set_image(url=str(img))
                    break
        if not embed.image.url and stickers:
            surl = getattr(stickers[0], "url", None)
            if surl and str(surl).lower().endswith((".png", ".gif", ".webp")):
                embed.set_image(url=str(surl))

    return embed, files


class Logger(commands.Cog):
    """Ghi lại nhật ký các hoạt động trong server."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_unload(self):
        global _MEDIA_SESSION
        sess, _MEDIA_SESSION = _MEDIA_SESSION, None
        if sess is not None and not sess.closed:
            try:
                await sess.close()
            except Exception as exc:
                log.debug("[Logger] đóng media session lỗi: %s", exc)

    async def get_log_channel(self, guild: discord.Guild, event_key: str):
        guild_id = str(guild.id)
        if not await async_is_module_enabled(guild_id, "logger"):
            return None
            
        settings = await async_get_logger_settings(guild_id)
        if not settings.get("log_channel_id"):
            return None
            
        # Check if this specific event type is enabled
        if not settings.get(event_key, 0):
            return None
            
        channel = guild.get_channel(int(settings["log_channel_id"]))
        return channel

    # 1. Message Events
    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        log_channel = await self.get_log_channel(message.guild, "log_message_delete")
        if not log_channel: return

        s = await async_get_guild_settings(str(message.guild.id))
        embed, files = await _build_deleted_log(message, s)

        try:
            if files:
                await log_channel.send(embed=embed, files=files)
            else:
                await log_channel.send(embed=embed)
        except Exception as exc:
            # Upload file lỗi (quá lớn/quyền...) → vẫn gửi embed để không mất log,
            # kèm preview URL ảnh đầu tiên nếu embed chưa có ảnh.
            log.warning("[Logger] gửi log xóa kèm ảnh thất bại, thử gửi embed: %s", exc)
            if files:
                try:
                    if not embed.image.url:
                        for att in (message.attachments or []):
                            if _is_image_attachment(att):
                                url = _attachment_preview_url(att)
                                if url:
                                    embed.set_image(url=url)
                                    break
                    await log_channel.send(embed=embed)
                except Exception as exc2:
                    log.warning("[Logger] gửi log xóa embed thất bại: %s", exc2)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if before.author.bot or not before.guild:
            return
        if before.content == after.content:
            return
            
        log_channel = await self.get_log_channel(before.guild, "log_message_edit")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(before.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.msg_edit_title")),
            description=tr(s, "logger.msg_edit_desc", user=before.author.mention, channel=before.channel.mention, url=after.jump_url),
            color=COLOR_UPDATE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        empty_txt = tr(s, "logger.empty")
        embed.add_field(name=tr(s, "logger.before"), value=before.content[:1024] or empty_txt, inline=False)
        embed.add_field(name=tr(s, "logger.after"), value=after.content[:1024] or empty_txt, inline=False)
        embed.set_author(name=f"{before.author.name} ({before.author.id})", icon_url=before.author.display_avatar.url)
        embed.set_footer(text=f"Message ID: {before.id}")
        
        try: await log_channel.send(embed=embed)
        except Exception: pass

    # 2. Member Events
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        log_channel = await self.get_log_channel(member.guild, "log_member_join_leave")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(member.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.member_join_title")),
            description=tr(s, "logger.member_join_desc", user=member.mention),
            color=COLOR_JOIN,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        embed.add_field(name=tr(s, "logger.account_created"), value=f"<t:{int(member.created_at.timestamp())}:R>")
        embed.set_author(name=f"{member.name} ({member.id})", icon_url=member.display_avatar.url)
        embed.set_footer(text=tr(s, "logger.member_num_footer", cnt=member.guild.member_count))
        
        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        # Kiểm tra audit log trước để biết là kick hay leave: kick dùng công tắc
        # log_member_kick_ban riêng, không phụ thuộc log_member_join_leave.
        kick_entry = None
        if member.guild.me.guild_permissions.view_audit_log:
            try:
                async for entry in member.guild.audit_logs(limit=5, action=discord.AuditLogAction.kick):
                    if entry.target.id == member.id and (discord.utils.utcnow() - entry.created_at).total_seconds() < 5:
                        kick_entry = entry
                        break
            except Exception:
                pass

        log_channel = await self.get_log_channel(
            member.guild, "log_member_kick_ban" if kick_entry else "log_member_join_leave"
        )
        if not log_channel: return

        s = await async_get_guild_settings(str(member.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.member_leave_title")),
            description=tr(s, "logger.member_leave_desc", user=member.mention),
            color=COLOR_LEAVE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        embed.set_author(name=f"{member.name} ({member.id})", icon_url=member.display_avatar.url)

        if kick_entry is not None:
            embed.title = f"{e('zb_logger')} " + tr(s, "logger.member_kick_title")
            embed.description = tr(s, "logger.member_kick_desc", user=member.mention, by=kick_entry.user.mention)
            embed.add_field(name=tr(s, "automod.dm_reason"), value=kick_entry.reason or tr(s, "automod.none"))

        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        log_channel = await self.get_log_channel(guild, "log_member_kick_ban")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.ban_title")),
            description=tr(s, "logger.ban_desc", user=user.mention),
            color=COLOR_MOD,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        embed.set_author(name=f"{user.name} ({user.id})", icon_url=user.display_avatar.url if user.display_avatar else None)
        
        if guild.me.guild_permissions.view_audit_log:
            try:
                async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
                    if entry.target.id == user.id and (discord.utils.utcnow() - entry.created_at).total_seconds() < 5:
                        embed.description = tr(s, "logger.ban_by_desc", user=user.mention, by=entry.user.mention)
                        embed.add_field(name=tr(s, "automod.dm_reason"), value=entry.reason or tr(s, "automod.none"))
                        break
            except Exception:
                pass
                
        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        log_channel = await self.get_log_channel(guild, "log_member_kick_ban")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.unban_title")),
            description=tr(s, "logger.unban_desc", user=user.mention),
            color=COLOR_JOIN,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        embed.set_author(name=f"{user.name} ({user.id})", icon_url=user.display_avatar.url if user.display_avatar else None)
        
        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.roles == after.roles:
            return
            
        log_channel = await self.get_log_channel(before.guild, "log_member_role_change")
        if not log_channel: return
        
        added_roles = [r for r in after.roles if r not in before.roles]
        removed_roles = [r for r in before.roles if r not in after.roles]
        
        if not added_roles and not removed_roles:
            return
            
        s = await async_get_guild_settings(str(before.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.role_change_title")),
            description=tr(s, "logger.role_change_desc", user=before.mention),
            color=COLOR_UPDATE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        embed.set_author(name=f"{before.name} ({before.id})", icon_url=before.display_avatar.url)
        
        if added_roles:
            embed.add_field(name=tr(s, "logger.role_add"), value=" ".join([r.mention for r in added_roles]), inline=False)
        if removed_roles:
            embed.add_field(name=tr(s, "logger.role_remove"), value=" ".join([r.mention for r in removed_roles]), inline=False)
            
        try: await log_channel.send(embed=embed)
        except Exception: pass

    # 3. Channel Events
    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        log_channel = await self.get_log_channel(channel.guild, "log_channel_change")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(channel.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.ch_create_title")),
            description=tr(s, "logger.ch_create_desc", ch=channel.mention, name=channel.name),
            color=COLOR_CREATE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        log_channel = await self.get_log_channel(channel.guild, "log_channel_change")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(channel.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.ch_del_title")),
            description=tr(s, "logger.ch_del_desc", name=channel.name),
            color=COLOR_DELETE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        try: await log_channel.send(embed=embed)
        except Exception: pass

    # 4. Role Events
    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        log_channel = await self.get_log_channel(role.guild, "log_role_change")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(role.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.role_create_title")),
            description=tr(s, "logger.role_create_desc", role=role.mention, name=role.name),
            color=COLOR_CREATE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        log_channel = await self.get_log_channel(role.guild, "log_role_change")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(role.guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.role_del_title")),
            description=tr(s, "logger.role_del_desc", name=role.name),
            color=COLOR_DELETE,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        try: await log_channel.send(embed=embed)
        except Exception: pass

    # 5. Custom Events (Automod & Ticket)
    @commands.Cog.listener()
    async def on_automod_action(self, guild: discord.Guild, user: discord.Member, action_type: str, reason: str, jump_url: str = None):
        log_channel = await self.get_log_channel(guild, "log_automod")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(guild.id))
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.automod_violation_title")),
            description=tr(s, "logger.automod_violation_desc", user=user.mention),
            color=COLOR_MOD,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        embed.set_author(name=f"{user.name} ({user.id})", icon_url=user.display_avatar.url if hasattr(user, 'display_avatar') else None)
        embed.add_field(name=tr(s, "logger.action"), value=action_type, inline=True)
        embed.add_field(name=tr(s, "automod.dm_reason"), value=reason, inline=True)
        if jump_url:
            embed.add_field(name=tr(s, "logger.orig_msg"), value=tr(s, "logger.msg_link", url=jump_url), inline=False)
            
        try: await log_channel.send(embed=embed)
        except Exception: pass

    @commands.Cog.listener()
    async def on_ticket_action(self, guild: discord.Guild, user: discord.Member, action_type: str, ticket_name: str):
        log_channel = await self.get_log_channel(guild, "log_ticket")
        if not log_channel: return
        
        s = await async_get_guild_settings(str(guild.id))
        user_str = user.mention if user else tr(s, "logger.ticket_system")
        embed = discord.Embed(
            title=embed_title("zb_logger", tr(s, "logger.ticket_act_title")),
            description=tr(s, "logger.ticket_act_desc", user=user_str, action=action_type, name=ticket_name),
            color=COLOR_INFO,
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        try: await log_channel.send(embed=embed)
        except Exception: pass


async def setup(bot: commands.Bot):
    await bot.add_cog(Logger(bot))

