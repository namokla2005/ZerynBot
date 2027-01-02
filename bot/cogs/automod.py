"""
Cog: Automod
"""
import asyncio
import logging
import re
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

logger = logging.getLogger("BotV2.AutoMod")

import json

import checks
import discord
from discord import app_commands
from discord.ext import commands

import config
from database import (
    async_add_automod_warning,
    async_get_automod_settings,
    async_get_guild_settings,
    async_is_module_enabled,
    async_update_automod_settings,
)
from i18n import tr

try:
    from emojis import clean_title, e, embed_title
except (ImportError, ModuleNotFoundError):
    from bot.emojis import clean_title, e, embed_title


# ─── Helpers serialization overwrites (cho Anti-Raid lockdown) ─────────────────
def _ser_overwrite(overwrite):
    """PermissionOverwrite -> {perm: bool} (chỉ các quyền được set)."""
    if overwrite is None:
        return None
    data = {}
    for key, value in overwrite:
        if value is not None:
            data[str(key)] = bool(value)
    return data or None


def _deser_overwrite(data):
    if not data:
        return None
    return discord.PermissionOverwrite(**data)

# Extract domains from URLs
URL_PATTERN = re.compile(r'https?://((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,})')
# Domain trần (không scheme) — Discord tự linkify `discord-nitro.com/claim`,
# nên automod cũng phải thấy nó. Lookbehind @ để không bắt domain trong email.
BARE_DOMAIN_PATTERN = re.compile(r'(?<![\w@])((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,})(?![\w])')
# URL đầy đủ (gồm path/query) để bóc hostname bằng urlsplit và loại khỏi
# vùng quét domain trần; nếu không, `.../image.png` bị coi là domain `.png`.
URL_FULL_PATTERN = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
# Domain trần có thể kèm path (`example.com/image.png`): chỉ lấy group 1 làm host,
# nuốt luôn path để filename trong path không bị quét thành domain riêng.
BARE_URL_PATTERN = re.compile(
    r'(?<![\w@])((?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,})(?![a-zA-Z0-9-])(?:/[^\s<>"\']*)?',
    re.IGNORECASE,
)
# Đuôi file phổ biến cũng là TLD hợp lệ (.png, .zip, .mov, .md...). Chỉ dùng để
# bỏ qua domain trần trông như filename; URL có scheme và blacklist/global keyword
# vẫn được xét trước.
FILE_EXTENSIONS = frozenset({
    "png", "jpg", "jpeg", "jfif", "gif", "webp", "apng", "avif", "jxl", "bmp",
    "svg", "ico", "tif", "tiff", "heic", "heif", "jp2", "j2k", "psd", "psb",
    "raw", "cr2", "cr3", "nef", "nrw", "arw", "srf", "sr2", "dng", "orf", "rw2",
    "pef", "raf", "3fr", "tga", "exr", "hdr", "wbmp", "pbm", "pgm", "ppm",
    "pnm", "xbm", "xpm", "pcx", "dds", "fits", "ai", "eps", "indd", "sketch",
    "fig", "mp4", "mov", "webm", "mkv", "avi", "m4v", "wmv", "flv", "mpeg",
    "mpg", "3gp", "3g2", "mp3", "m4a", "m4b", "m4p", "wav", "flac", "ogg",
    "opus", "aac", "wma", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
    "txt", "rtf", "csv", "md", "json", "xml", "html", "css", "js", "ts", "zip",
    "rar", "7z", "tar", "gz", "bz2", "xz", "iso", "img", "bin", "apk", "exe",
    "msi", "dmg", "pkg", "deb", "rpm", "py", "java", "c", "cpp", "h", "cs",
    "go", "rs", "php", "rb", "sh", "bat", "ps1", "vtt", "srt", "ass", "sub",
    "epub", "mobi", "azw3", "ttf", "otf", "woff", "woff2",
})
# dsc.gg/dis.gd/invite.gg/discord.link là vanity/shortener mời Discord — chặn có
# chủ đích (nghiên cứu bypass xác nhận hay dùng để che invite); server muốn ngoại
# lệ thì thêm domain vào whitelist_links. `\.?` sau gg/io/me/li bắt `discord.gg./x`.
EXTRA_INVITE_SHORTENERS = ("dsc.gg", "dis.gd", "invite.gg", "discord.link")
DISCORD_INVITE_PATTERN = re.compile(
    r'(?:https?://)?(?:www\.)?(?:discord\.(?:gg|io|me|li)\.?|discord(?:app)?\.com/invite'
    r'|' + "|".join(re.escape(d) for d in EXTRA_INVITE_SHORTENERS) + r')/([a-zA-Z0-9-]+)',
    re.IGNORECASE)

GLOBAL_SAFE_DOMAINS = {
    "discord.com", "discord.gg", "discordapp.com", "discordapp.net", "discord.media",
    "youtube.com", "youtu.be",
    "facebook.com", "fb.com", "messenger.com",
    "google.com", "google.com.vn",
    "github.com",
    "tenor.com", "giphy.com",
    "twitter.com", "x.com",
    "instagram.com", "tiktok.com",
    "imgur.com", "reddit.com", "spotify.com",
    "twitch.tv", "steamcommunity.com", "roblox.com"
}

GLOBAL_BLACKLIST_KEYWORDS = [
    "discord-nitro", "free-nitro", "dlscord", "discorcl", "d1scord",
    "steam-nitro", "free-robux", "roblox-free", "steamcommunity-free",
    "discord-gift", "gift-discord", "nitro-gift", "boost-nitro"
]

# ─── Giải obfuscation cho pattern lừa đảo (invite / telegram / scam) ─────────
# Biến thể chỉ được so với pattern denylist — KHÔNG dùng cho luật unknown-host,
# để `hello,world` -> `hello.world` không bị chặn oan.
_PUNCT_TO_DOT = str.maketrans({",": ".", ";": ".", "·": ".", "•": ".", "․": ".", "﹒": "."})
_DOT_WORD_FORMS = (("[.]", "."), ("(.)", "."), ("{.}", "."), ("[dot]", "."),
                   ("(dot)", "."), ("{dot}", "."), (" dot ", "."))
_SPACED_DOT_RE = re.compile(r"\s*\.\s*")
_SPACED_SLASH_RE = re.compile(r"\s*/\s*")
# `{1,80}` chặn trên để không có lặp vô hạn; các lớp ký tự rời nhau (\s vs \w)
# nên không có dạng lồng nguy hiểm kiểu (a+)+ — không catastrophic backtracking.
_SPACED_SINGLE_RE = re.compile(r"(?<!\w)(\w)(?:\s+(\w)(?!\w)){1,80}(?!\w)")
# Cổng rẻ tiền: chỉ sinh biến thể khi nội dung CÓ dấu hiệu obfuscation
# (khoảng trắng quanh ./, [.]/(.), chữ "dot", dấu phẩy/chấm-phẩy/chấm-giữa,
# tg://, ký tự lạ cạnh dấu chấm). Tin thường đi thẳng qua, không tốn xử lý.
_DEOBF_TRIGGER_RE = re.compile(
    r"(?:\s[./]|[./]\s|\[\s*[.]|\(\s*[.]|\bdot\b|[,;·•․﹒]|tg://|[^\x00-\x7f][./]|[./][^\x00-\x7f])",
    re.IGNORECASE)
# Giới hạn cứng cho CPU Termux: chỉ giải obfuscation trên 2000 ký tự đầu
# (= giới hạn content của Discord). Phần vượt giới hạn vẫn được các luật cơ bản
# (domain extraction, blacklist, keyword) quét như thường.
_DEOBF_MAX_LEN = 2000
_TELEGRAM_LINK_RE = re.compile(r"(?:(?<![\w.])t\.me(?![\w.])|tg://\S+)", re.IGNORECASE)
# Emoji: base pictograph + modifier/VS/ZWJ để chuỗi ZWJ (👨‍👩‍👧‍👦) tính 1 đơn vị.
_EMOJI_BASE_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
_EMOJI_MODIFIERS = frozenset("\ufe0f\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF")


def _join_spaced_run(match) -> str:
    """`d i s c o r d` -> `discord` — callback của _SPACED_SINGLE_RE."""
    return re.sub(r"\s+", "", match.group(0))


def deobfuscated_variants(text: str) -> list[str]:
    """Sinh biến thể đã giải obfuscation của `text` (đã normalize) để so denylist.

    Bao phủ: `discord. gg`, `d i s c o r d . g g`, `t[.]me`/`t[dot]me`,
    `discord(.)gg`, `discord,gg`/`discord;gg`/`discord·gg`, `discord.🔥gg`.
    Chỉ dùng cho invite/telegram/scam. Giới hạn cứng 2000 ký tự đầu; kết quả
    tối đa ~12 biến thể sau dedupe. Cấu trúc: BUILD các danh sách trước, DEDUPE
    một lần ở cuối — không sửa danh sách trong lúc duyệt.
    """
    text = (text or "")[:_DEOBF_MAX_LEN]

    # Bước 1: ba "hạt giống" — đã gộp dấu chấm/ký tự đơn/khoảng trắng.
    x = text
    for old, new in _DOT_WORD_FORMS:
        x = x.replace(old, new)
    x = _SPACED_DOT_RE.sub(".", x)
    x = _SPACED_SLASH_RE.sub("/", x)
    y = _SPACED_SINGLE_RE.sub(_join_spaced_run, x)
    z = re.sub(r"\s+", "", y)

    # Bước 2: các danh sách phái sinh — build xong hết mới dùng.
    seeds = [x, y, z]
    punct_stage = [s.translate(_PUNCT_TO_DOT) for s in seeds]
    ascii_sources = seeds + punct_stage
    ascii_stage = ["".join(ch for ch in s if ord(ch) < 128)
                   for s in ascii_sources if any(ord(ch) >= 128 for ch in s)]

    # Bước 3: dedupe một lần — vòng duyệt chỉ ĐỌC list ứng viên đã build.
    out: list[str] = []
    for candidate in seeds + punct_stage + ascii_stage:
        if candidate and candidate != text and candidate not in out:
            out.append(candidate)
    return out


def count_emoji_units(text: str) -> int:
    """Đếm emoji theo 'đơn vị' — chuỗi ZWJ (👨‍👩‍👧‍👦) tính 1, modifier không tính."""
    i, n, count = 0, len(text), 0
    while i < n:
        if not _EMOJI_BASE_RE.match(text[i]):
            i += 1
            continue
        count += 1
        i += 1
        while i < n and text[i] in _EMOJI_MODIFIERS:
            i += 1
        while i < n and text[i] == "\u200d":
            nxt = i + 1
            if nxt < n and _EMOJI_BASE_RE.match(text[nxt]):
                i = nxt + 1
                while i < n and text[i] in _EMOJI_MODIFIERS:
                    i += 1
            else:
                break
    return count


# ─── Chuẩn hóa văn bản trước khi so khớp (chống bypass bằng Unicode) ──────────
_ZERO_WIDTH_RE = re.compile(r"[​‌‍⁠﻿­]")


def normalize_scan_text(text: str) -> str:
    """NFKC -> bỏ zero-width -> folding ký tự giả Latin -> lower.

    Ba lớp bypass khác nhau, mỗi lớp cần một bước riêng:
      - zero-width (`free​nitro`) -> bị cắt bằng _ZERO_WIDTH_RE.
      - fullwidth/ligature (`ｎｉｔｒｏ`) -> NFKC quy về ASCII.
      - homoglyph Cyrillic (`dљscord`) -> KHÔNG được NFKC xử lý (NFKC không phải
        bảng confusables), nên cần HOSTILE_LOOKALIKES riêng. Chỉ cần một bảng nhỏ các
        ký tự hay dùng trong từ khóa lừa đảo, đủ cho 'discord-nitro'/'freenitro'.
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = unicodedata.normalize("NFKD", text)
    # Bỏ dấu combining: `free\u0301-nitro` phải khớp `free-nitro`.
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _ZERO_WIDTH_RE.sub("", text).lower()
    return text.translate(HOSTILE_LOOKALIKES)


# Bảng tra ký tự ngoài Latin bị nhìn nhầm thành chữ Latin hay dùng trong từ khóa scam.
HOSTILE_LOOKALIKES = {ord(c): ord(t) for c, t in [
    ("а", "a"), ("б", "b"), ("с", "c"), ("д", "d"), ("е", "e"), ("f", "f"),
    ("ɡ", "g"), ("і", "i"), ("ј", "j"), ("к", "k"), ("м", "m"), ("о", "o"),
    ("р", "p"), ("т", "t"), ("s", "s"), ("v", "v"), ("ѕ", "s"), ("х", "x"),
    ("у", "y"), ("ԁ", "d"), ("ԏ", "y"), ("օ", "o"), ("ɑ", "a"), ("σ", "o"),
    ("‐", "-"), ("‑", "-"), ("‒", "-"), ("–", "-"), ("—", "-"), ("―", "-"),
    ("−", "-"), ("。", "."), ("．", "."),
]}


def _embed_scan_parts(emb) -> list[str]:
    """Văn bản trong một embed mà automod phải xét (kể cả url)."""
    parts = [getattr(emb, "title", None) or "", getattr(emb, "description", None) or "",
             getattr(emb, "url", None) or ""]
    for field in getattr(emb, "fields", None) or []:
        parts += [getattr(field, "name", None) or "", getattr(field, "value", None) or ""]
    footer = getattr(emb, "footer", None)
    if footer is not None:
        parts.append(getattr(footer, "text", None) or "")
    author = getattr(emb, "author", None)
    if author is not None:
        parts.append(getattr(author, "name", None) or "")
    return parts


def message_scan_parts(message) -> list[str]:
    """Mọi phần văn bản của message mà automod PHẢI xét tới.

    Trước đây chỉ `message.content.lower()` được dùng, nên nhét link lừa đảo vào embed
    (title/description/field/footer/author/url) hoặc gửi sticker có tên chứa từ khóa là
    qua mặt hoàn toàn mà không cần lách Unicode. Tin FORWARD chứa nội dung gốc trong
    `message_snapshots` — không quét snapshot là bypass.
    """
    parts = [message.content or ""]
    for emb in getattr(message, "embeds", None) or []:
        parts += _embed_scan_parts(emb)
    for snap in getattr(message, "message_snapshots", None) or []:
        parts.append(getattr(snap, "content", None) or "")
        for emb in getattr(snap, "embeds", None) or []:
            parts += _embed_scan_parts(emb)
        for att in getattr(snap, "attachments", None) or []:
            parts.append(getattr(att, "url", None) or "")
    for st in getattr(message, "stickers", None) or []:
        parts += [getattr(st, "name", None) or "", getattr(st, "description", None) or ""]
    poll = getattr(message, "poll", None)
    if poll is not None:
        parts.append(getattr(poll, "question", None) or "")
        for answer in getattr(poll, "answers", None) or []:
            parts.append(getattr(answer, "text", None) or "")
    for att in getattr(message, "attachments", None) or []:
        parts.append(getattr(att, "url", None) or "")
    return parts


def message_scan_text(message) -> str:
    return normalize_scan_text(chr(10).join(message_scan_parts(message)))


_SPAM_SURFACE_LIMIT = 65536
_INLINE_MARKDOWN_RE = re.compile(
    r"(?P<delimiter>\*{1,2}|_{1,2}|~{2}|\|{2}|`{1,3})(?P<body>[^*_~|`\n]{1,4096})(?P=delimiter)"
)


def _text_flood(part: str) -> bool:
    """Linear, bounded scan. Do not combine independent metadata into lines."""
    part = part[:_SPAM_SURFACE_LIMIT]
    marks = heavy_clusters = run = total_run = 0
    for ch in part:
        # Ordinary accents are allowed, but an eight-mark stack is not prose.
        combining = unicodedata.combining(ch)
        total_run = total_run + 1 if combining else 0
        if total_run >= 8:
            return True
        # Variation selectors/ZWJ are emoji presentation, not Zalgo.
        decorative = (0x0300 <= ord(ch) <= 0x036F or 0x1AB0 <= ord(ch) <= 0x1AFF
                      or 0x1DC0 <= ord(ch) <= 0x1DFF or 0x20D0 <= ord(ch) <= 0x20FF
                      or 0xFE20 <= ord(ch) <= 0xFE2F)
        # Arabic/Hebrew/Indic vowel points are writing, not decorative overlays.
        if combining and decorative and ch not in "̧̨̛̣̀́̂̃̄̆̇̈̉̊̋̌":
            marks += 1
            run += 1
            if run == 2:
                heavy_clusters += 1
            if run >= 8:
                return True
        else:
            run = 0
    if marks >= 8 and heavy_clusters >= 3:
        return True
    counts = {}
    for line in part.splitlines():
        # Retain accents and punctuation; formatting/case/spacing alone may vary.
        line = " ".join(line.strip().casefold().split())
        if len(line) < 4 or not any(ch.isalnum() for ch in line):
            continue
        counts[line] = counts.get(line, 0) + 1
        if counts[line] >= 6:
            return True
    return False


def message_has_text_flood(message) -> bool:
    remaining = _SPAM_SURFACE_LIMIT
    for part in message_scan_parts(message):
        if remaining <= 0:
            break
        if _text_flood(part[:remaining]):
            return True
        remaining -= len(part)
    return False


def _looks_like_filename(domain: str) -> bool:
    """`image.png` / `file.zip` trông như domain vì đuôi file cũng là TLD."""
    return "." in domain and domain.rsplit(".", 1)[-1].lower() in FILE_EXTENSIONS


def extract_domains(text: str) -> list[tuple[str, str]]:
    """Trả [(hostname, "url"|"bare")] — parse host, KHÔNG quét filename trong path.

    - URL có scheme: dùng urlsplit.hostname để xử lý cả userinfo/port
      (`https://discord.com@evil.example` phải là evil.example, không phải discord.com).
    - Domain trần: BARE_URL_PATTERN nuốt luôn path, nên `example.com/image.png`
      chỉ trả example.com; `.../image.png` không bao giờ thành domain riêng.
    """
    text = text or ""
    found: list[tuple[str, str]] = []

    for match in URL_FULL_PATTERN.finditer(text):
        raw = match.group(0).rstrip(".,;:!?)]}'\"")
        try:
            host = urlsplit(raw).hostname
        except ValueError:
            host = None
        if host:
            found.append((host.lower().rstrip("."), "url"))

    bare_text = URL_FULL_PATTERN.sub(" ", text)
    for match in BARE_URL_PATTERN.finditer(bare_text):
        host = (match.group(1) or "").lower().rstrip(".")
        if host:
            found.append((host, "bare"))

    # Giữ source "url" nếu cùng host xuất hiện cả dạng URL lẫn bare.
    deduped: dict[str, str] = {}
    for host, source in found:
        if host not in deduped or (source == "url" and deduped[host] == "bare"):
            deduped[host] = source
    return list(deduped.items())


class Automod(commands.Cog):
    """Bảo vệ server tự động (Automods)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Structure: { guild_id: { user_id: [timestamps] } }
        self.spam_cache = defaultdict(lambda: defaultdict(list))
        # Anti-Raid: { guild_id: [join timestamps] }
        self.join_cache = defaultdict(list)
        # Anti-Nuke: { guild_id: [(timestamp, kind)] }
        self.nuke_cache = defaultdict(list)
        # Guilds đang ở trạng thái lockdown (in-memory; persist qua DB raid_locked)
        self.raid_locked_guilds = set()
        # Lần cuối xử lý nuke để tránh lặp hành động
        self.nuke_last_handled = {}
        # Background task to clean up spam cache every 10 minutes to prevent RAM leak
        self._cache_cleanup_task = asyncio.create_task(self._cleanup_spam_cache())

    async def _cleanup_spam_cache(self):
        """Periodically clear stale spam cache entries to prevent memory leak."""
        while True:
            await asyncio.sleep(600)  # every 10 minutes
            now = time.time()
            for guild_id in list(self.spam_cache.keys()):
                for user_id in list(self.spam_cache[guild_id].keys()):
                    self.spam_cache[guild_id][user_id] = [
                        t for t in self.spam_cache[guild_id][user_id] if now - t < 5
                    ]
                    if not self.spam_cache[guild_id][user_id]:
                        del self.spam_cache[guild_id][user_id]
                if not self.spam_cache[guild_id]:
                    del self.spam_cache[guild_id]

    def cog_unload(self):
        self._cache_cleanup_task.cancel()

    async def _reason_lang(self, guild) -> dict:
        """Guild settings — thu duyet duy nhat mang key `language`.

        `settings` cua automod (async_get_automod_settings) KHONG co `language`, nen
        dung no trong tr() khien ngon ngu cua server bi bo qua im lang — server en/zh
        nhan mai ly do tieng Viet.

        PHAI nuot loi: day nam tren duong xu ly vi pham, mot loi DB ném exception ra
        se lam chet toan bo quy tắc automod cua tin nhan do (bo loc bi mu).
        """
        if guild is None:
            return {}
        try:
            return await async_get_guild_settings(str(guild.id))
        except Exception:
            return {}

    async def _handle_violation(self, message: discord.Message, reason: str, settings: dict):
        guild = message.guild
        member = message.author
        guild_id = str(guild.id)
        s = await async_get_guild_settings(guild_id)
        
        try:
            await message.delete()
        except discord.HTTPException:
            # Forbidden (thiếu quyền) hay NotFound (đã bị xoá) / lỗi HTTP khác:
            # vẫn phải ghi cảnh báo và áp hình phạt, không để lỗi xoá tin làm hỏng luồng.
            pass

        warnings = await async_add_automod_warning(guild_id, str(member.id))
        
        if warnings == 1:
            try:
                # Public warning (Short & clean, no bad word exposed)
                embed = discord.Embed(
                    description=tr(s, "automod.warning_desc", user=member.mention),
                    color=config.COLOR_ERROR
                )
                msg = await message.channel.send(content=member.mention, embed=embed)
                
                try:
                    await msg.delete(delay=15.0)
                except Exception:
                    pass
                
                # Send DM with detailed reason
                dm_embed = discord.Embed(
                    title=embed_title("zb_warn", tr(s, "automod.dm_warning_title")),
                    description=tr(s, "automod.dm_warning_desc", guild=guild.name),
                    color=config.COLOR_ERROR
                )
                dm_embed.add_field(name=tr(s, "automod.dm_reason"), value=reason, inline=False)
                original_text = message.content[:1000] + ("..." if len(message.content) > 1000 else "")
                dm_embed.add_field(name=tr(s, "automod.dm_content"), value=f"```text\n{original_text}\n```", inline=False)
                
                try:
                    await member.send(embed=dm_embed)
                except discord.Forbidden:
                    pass  # User has DMs disabled
                    
                # P2: dispatch KEY ổn định ("warn") thay vì chuỗi đã dịch — trước đây
                # stats.py phải đoán ngôn ngữ ("Cảnh báo"/"Warn"/"禁言"...) nên thêm
                # locale mới là biểu đồ thống kê vỡ.
                self.bot.dispatch('automod_action', guild, member, "warn", reason, message.jump_url)
            except discord.Forbidden:
                pass
        else:
            # 2nd or more time: Timeout
            # Parse AN TOÀN trước khối try: nếu `timeout_duration_minutes` bị đặt thành
            # chuỗi rác thì `timeout_mins` sẽ không được gán, và khối log bên dưới
            # (dùng f"Timeout {timeout_mins} phút") sẽ nổ NameError.
            try:
                timeout_mins = int(settings.get("timeout_duration_minutes", 5) or 5)
            except (TypeError, ValueError):
                timeout_mins = 5
            try:
                until = discord.utils.utcnow() + timedelta(minutes=timeout_mins)
                await member.timeout(until, reason=f"Automod: {reason}")
                
                # Public notification
                embed = discord.Embed(
                    description=tr(s, "automod.timeout_desc", user=member.mention, minutes=timeout_mins),
                    color=config.COLOR_ERROR
                )
                msg = await message.channel.send(embed=embed)
                try:
                    await msg.delete(delay=15.0)
                except Exception:
                    pass
                
                # Send DM
                dm_embed = discord.Embed(
                    title=embed_title("zb_timeout", tr(s, "automod.dm_timeout_title")),
                    description=tr(s, "automod.dm_timeout_desc", guild=guild.name),
                    color=config.COLOR_ERROR
                )
                dm_embed.add_field(name=tr(s, "automod.dm_reason"), value=reason, inline=False)
                dm_embed.add_field(name=tr(s, "automod.dm_penalty"), value=tr(s, "automod.dm_penalty_val", minutes=timeout_mins), inline=False)
                try:
                    await member.send(embed=dm_embed)
                except Exception:
                    pass
                
                self.bot.dispatch('automod_action', guild, member, "timeout", reason, message.jump_url)
            except discord.Forbidden:
                pass
            except Exception as e:
                logger.warning(f"[Automod] Error timeout member: {e}")

            # Send to Log Channel and Ping Role
            log_channel_id = settings.get("log_channel_id")
            if log_channel_id:
                try:
                    channel = guild.get_channel(int(log_channel_id))
                except (TypeError, ValueError):
                    channel = None
                if channel:
                    notify_role_id = settings.get("notify_role_id")
                    ping_role = f"<@&{notify_role_id}> " if notify_role_id else ""
                    
                    log_embed = discord.Embed(
                        title=embed_title("zb_cat_automod", tr(s, "automod.log_title")),
                        color=config.COLOR_ERROR,
                        timestamp=datetime.now(timezone.utc)
                    )
                    log_embed.add_field(name=tr(s, "automod.log_user"), value=f"{member.mention} (`{member.id}`)", inline=True)
                    log_embed.add_field(name=tr(s, "automod.log_channel"), value=message.channel.mention, inline=True)
                    log_embed.add_field(name=tr(s, "automod.dm_reason"), value=reason, inline=False)
                    log_embed.add_field(name=tr(s, "automod.dm_penalty"), value=tr(s, "automod.timeout_phut", timeout_mins=timeout_mins), inline=False)
                    log_embed.add_field(name=tr(s, "automod.dm_content"), value=message.content[:1024] or "[No text content]", inline=False)
                    
                    try:
                        await channel.send(content=tr(s, "automod.log_notify_text", role=ping_role), embed=log_embed)
                    except discord.Forbidden:
                        pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        settings = await self._automod_gate(message)
        if settings is None:
            return

        # `guild_id` duoc nhanh spam ben duoi dung de danh chiem spam_cache; trc day no
        # duoc gan o phan "immune users" da duoc _automod_gate thau the — xoa trung
        # khai bao ma khong di chuyen gan la NameError moi tin nhan trong kenh co spam.
        guild_id = str(message.guild.id)
        content = message_scan_text(message)

        # 1. Spam check (5 messages in 5 seconds)
        spam_allowed_channels = settings.get("spam_allowed_channels", [])
        is_spam_allowed = str(message.channel.id) in spam_allowed_channels
        
        if settings.get("spam_enabled") and not is_spam_allowed:
            user_id = str(message.author.id)
            now = time.time()
            timestamps = self.spam_cache[guild_id][user_id]
            
            # Remove old timestamps (older than 5 seconds)
            timestamps = [t for t in timestamps if now - t < 5]
            timestamps.append(now)
            self.spam_cache[guild_id][user_id] = timestamps
            
            if len(timestamps) > 5:
                # Trigger spam
                self.spam_cache[guild_id][user_id] = [] # Reset to prevent loop
                return await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.spam_gui_tin_nhan_qua"), settings)

            # 1b. Emoji flood — mặc định 8 emoji (chuỗi ZWJ tính 1 đơn vị); chỉnh
            # bằng key `max_emoji`; tắt chung với công tắc chống spam.
            try:
                max_emoji = int(settings.get("max_emoji", 8) or 8)
            except (TypeError, ValueError):
                max_emoji = 8
            emoji_count = count_emoji_units(message.content or "")
            if emoji_count >= max_emoji:
                return await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.spam_emoji_qua_nhieu", count=emoji_count), settings)

        if (settings.get("spam_enabled") and not is_spam_allowed
                and message_has_text_flood(message)):
            return await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.spam_text_flood"), settings)

        if await self._check_text_rules(message, settings, content):
            return


        # 5. Anti-CAPS check
        if settings.get("anti_caps_enabled") and len(message.content) > 10:
            letters = [c for c in message.content if c.isalpha()]
            if letters:
                uppercase_count = sum(1 for c in letters if c.isupper())
                ratio = uppercase_count / len(letters)
                if ratio > 0.7:
                    return await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.spam_chu_in_hoa_caps", p1=int(ratio * 100)), settings)

        # 6. Anti-Mention spam check
        if settings.get("anti_mentions_enabled"):
            max_mentions = int(settings.get("max_mentions", 5) or 5)
            # @everyone/@here: chặn nếu người gửi KHÔNG thuộc nhóm được miễn.
            # Miễn tường minh tại chỗ: quyền mention_everyone, Administrator,
            # hoặc Manage Messages (chủ server/admin/mod cũng đã bị
            # _automod_gate lọc TRƯỚC đó — đây là lớp thứ hai, không chỉ dựa
            # vào một permission bit duy nhất). Thiếu attribute -> fail-closed.
            if getattr(message, "mention_everyone", False):
                gp = getattr(message.author, "guild_permissions", None)
                can_ping_everyone = bool(gp) and any((
                    getattr(gp, "mention_everyone", False),
                    getattr(gp, "administrator", False),
                    getattr(gp, "manage_messages", False),
                ))
                if not can_ping_everyone:
                    return await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.tag_everyone_here"), settings)
            total_mentions = len(message.mentions) + len(message.role_mentions)
            if total_mentions > max_mentions:
                return await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.tag_qua_nhieu_nguoi_role", total_mentions=total_mentions, max_mentions=max_mentions), settings)

    async def _automod_gate(self, message: discord.Message):
        """Trả về settings nếu message này thuộc diện automod phải xét, ngược lại None.

        Gom chung cho `on_message` và `on_message_edit` để hai đường không thể lệch
        nhau (free pass cho tin nhắn đã sửa, hoặc quên bỏ qua admin/m kênh khác).
        """
        if message.author.bot or not message.guild:
            return None
        author = message.author
        is_member = isinstance(author, discord.Member)
        if is_member:
            if (author == message.guild.owner
                    or author.guild_permissions.manage_messages
                    or author.guild_permissions.administrator):
                return None
        guild_id = str(message.guild.id)
        if not await async_is_module_enabled(guild_id, "automods"):
            return None
        settings = await async_get_automod_settings(guild_id)
        immune_roles = settings.get("immune_roles", [])
        if immune_roles and is_member:
            for role in author.roles:
                if str(role.id) in immune_roles:
                    return None
        return settings

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        """Luật văn bản cũng phải chạy khi EDIT nội dung.

        Before: chỉ có `on_message`, nênmodus operandi thực tế của scam là gửi một tin
        vô hại rồi edit thành link lừa đảo — automod không bao giờ nhìn thấy gì.
        """
        if after.guild is None:
            return
        same_text = message_scan_parts(before) == message_scan_parts(after)
        if same_text:
            return
        settings = await self._automod_gate(after)
        if settings is None:
            return
        if (settings.get("spam_enabled")
                and str(getattr(getattr(after, "channel", None), "id", "")) not in settings.get("spam_allowed_channels", [])
                and message_has_text_flood(after)):
            await self._handle_violation(after, tr(await self._reason_lang(after.guild), "automod.spam_text_flood"), settings)
            return
        if await self._check_text_rules(after, settings, message_scan_text(after)):
            return

        # Edit cũng phải chịu anti-caps/anti-mentions (spam không đếm lại để tránh
        # một tin nhắn bị sửa nhiều lần thành spam oan).
        if settings.get("anti_caps_enabled") and len(after.content) > 10:
            letters = [c for c in after.content if c.isalpha()]
            if letters:
                ratio = sum(1 for c in letters if c.isupper()) / len(letters)
                if ratio > 0.7:
                    await self._handle_violation(
                        after,
                        tr(await self._reason_lang(after.guild), "automod.spam_chu_in_hoa_caps", p1=int(ratio * 100)),
                        settings,
                    )
                    return
        if settings.get("anti_mentions_enabled"):
            max_mentions = int(settings.get("max_mentions", 5) or 5)
            if getattr(after, "mention_everyone", False):
                gp = getattr(after.author, "guild_permissions", None)
                can_ping_everyone = bool(gp) and any((
                    getattr(gp, "mention_everyone", False),
                    getattr(gp, "administrator", False),
                    getattr(gp, "manage_messages", False),
                ))
                if not can_ping_everyone:
                    await self._handle_violation(
                        after,
                        tr(await self._reason_lang(after.guild), "automod.tag_everyone_here"),
                        settings,
                    )
                    return
            total_mentions = len(after.mentions) + len(after.role_mentions)
            if total_mentions > max_mentions:
                await self._handle_violation(
                    after,
                    tr(await self._reason_lang(after.guild), "automod.tag_qua_nhieu_nguoi_role", total_mentions=total_mentions, max_mentions=max_mentions),
                    settings,
                )
                return

    async def _check_text_rules(self, message: discord.Message, settings: dict, content: str) -> bool:
        """Chạy các luật dựa trên NỘI DUNG VĂN BẢN. Trả về True nếu đã xử lý vi phạm.

        Tách riêng để `on_message` và `on_message_edit` dùng chung một luật: trước đây
        chỉ có `on_message`, nên gửi tin nhắn vô hại rồi EDIT thêm link/từ cấm là qua mặt
        automod hoàn toàn. `content` là văn bản đã chuẩn hóa (xem message_scan_text) gồm cả
        embed và sticker — những thứ không nằm trong message.content.
        """
        # Biến thể đã giải obfuscation (`discord. gg`, `t[.]me`, `discord,gg`...)
        # dùng cho pattern invite/telegram/scam; KHÔNG dùng cho luật unknown-host.
        # Chỉ sinh khi công tắc liên quan bật VÀ nội dung có dấu hiệu obfuscation
        # (_DEOBF_TRIGGER_RE). Chi phí: cổng rẻ ~5µs; khi có dấu hiệu ~1.5ms/tin
        # 2400 ký tự (đo trên PC) — không đáng kể với Termux.
        variants = []
        if (settings.get("links_enabled") or settings.get("anti_invite_enabled")) \
                and _DEOBF_TRIGGER_RE.search(content):
            variants = deobfuscated_variants(content)

        # 2. Bad words check
        if settings.get("bad_words_enabled"):
            bad_words = settings.get("bad_words", [])
            # Strip only Discord inline formatting, never whitespace, hyphens,
            # dots or arbitrary punctuation (which would concatenate prose).
            unformatted = content
            for _ in range(3):
                unformatted = _INLINE_MARKDOWN_RE.sub(r"\g<body>", unformatted)
            for word in bad_words:
                needle = normalize_scan_text(word)
                if needle and (needle in content or needle in unformatted):
                    await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.su_dung_tu_cam", word=word), settings)
                    return True

        # 3. Links check — luôn chạy khi bật, kể cả domain trần không scheme.
        if settings.get("links_enabled"):
            whitelist = settings.get("whitelist_links", [])
            domains = extract_domains(content)

            violation_reason = None
            blacklist = settings.get("blacklist_links", [])
            for domain, source in domains:
                # Bo "www." de so khop voi whitelist luu dang tran domain
                # (`youtube.com`), khong phai `www.youtube.com`.
                domain_lower = domain.lower()
                if domain_lower.startswith("www."):
                    domain_lower = domain_lower[4:]

                # 3.0 Blacklist của server — ưu tiên CAO NHẤT.
                # Trước đây `blacklist_links` được dashboard lưu nhưng chưa bao giờ
                # dùng để chặn: domain bị cấm vẫn qua được nếu nằm trong whitelist
                # hoặc trong danh sách global-safe.
                for b_link in blacklist:
                    b_domain = str(b_link).lower().replace("https://", "").replace("http://", "").split("/")[0].strip()
                    if b_domain and (domain_lower == b_domain or domain_lower.endswith(f".{b_domain}")):
                        violation_reason = f"Gửi link nằm trong Blacklist: {domain}"
                        break
                if violation_reason:
                    break

                # 3a. Check Whitelist (User + Global)
                is_whitelisted = False
                for w_link in whitelist:
                    w_link = w_link.lower().replace("https://", "").replace("http://", "").split("/")[0]
                    if domain_lower == w_link or domain_lower.endswith(f".{w_link}"):
                        is_whitelisted = True
                        break

                if not is_whitelisted:
                    for safe_domain in GLOBAL_SAFE_DOMAINS:
                        if domain_lower == safe_domain or domain_lower.endswith(f".{safe_domain}"):
                            is_whitelisted = True
                            break

                if is_whitelisted:
                    continue  # This link is safe, check next one

                # 3b. Check Global Blacklist (Fake/Scam) — highest priority.
                # Chạy TRƯỚC file-extension skip để `discord-nitro.zip` vẫn bị chặn.
                for bad_kw in GLOBAL_BLACKLIST_KEYWORDS:
                    if bad_kw in domain_lower:
                        violation_reason = f"Gửi link giả mạo/lừa đảo: {domain}"
                        break
                if violation_reason:
                    break

                # 3c. Token trần trông như filename (`image.png`, `file.zip`) không
                # phải link. Chỉ áp dụng cho bare token; URL có scheme vẫn bị xét
                # hostname như bình thường.
                if source == "bare" and _looks_like_filename(domain_lower):
                    continue

                # 3d. Block unknown links
                violation_reason = f"Gửi link không rõ nguồn gốc: {domain}"
                break  # Found a violating link, stop checking others

            if violation_reason:
                await self._handle_violation(message, violation_reason, settings)
                return True

            # 3e. Telegram deep-link (`t.me`, `tg://`), kể cả dạng obfuscated
            # (`t[.]me`, `t . m e`) — không phụ thuộc domain extraction.
            if _TELEGRAM_LINK_RE.search(content) or any(
                    _TELEGRAM_LINK_RE.search(v) for v in variants):
                await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.link_telegram"), settings)
                return True

            # 3f. Từ khóa scam trên biến thể đã giải (`discord-nitro[.]com`).
            for variant in variants:
                if any(kw in variant for kw in GLOBAL_BLACKLIST_KEYWORDS):
                    await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.link_gia_mao_bien_the"), settings)
                    return True

        # 4. Anti-Invite links check — cả trên biến thể đã giải obfuscation
        # (`discord. gg/abc`, `d i s c o r d . g g`, `discord(.)gg`, `discord,gg`...).
        if settings.get("anti_invite_enabled"):
            invite_hit = bool(DISCORD_INVITE_PATTERN.search(content))
            if not invite_hit:
                invite_hit = any(DISCORD_INVITE_PATTERN.search(v) for v in variants)
            if invite_hit:
                await self._handle_violation(message, tr(await self._reason_lang(message.guild), "automod.gui_link_moi_discord_server"), settings)
                return True
        return False

    # ══════════════════════════════════════════════════════════════════════════
    # ─── ANTI-RAID (Lockdown khi join ồ ạt) ───────────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if member.bot or not member.guild:
            return
        guild_id = str(member.guild.id)
        if not await async_is_module_enabled(guild_id, "automods"):
            return
        settings = await async_get_automod_settings(guild_id)
        if not settings.get("anti_raid_enabled"):
            return

        now = time.time()
        cache = self.join_cache[guild_id]
        cache.append(now)
        window = 60  # cửa sổ 60 giây
        self.join_cache[guild_id] = [t for t in cache if now - t <= window]

        threshold = int(settings.get("raid_join_per_window", 5) or 5)
        if len(self.join_cache[guild_id]) >= threshold:
            if guild_id in self.raid_locked_guilds or settings.get("raid_locked"):
                return
            await self._trigger_raid_lockdown(member.guild, settings, len(self.join_cache[guild_id]))

    async def _trigger_raid_lockdown(self, guild: discord.Guild, settings: dict, count: int):
        """Khi phát hiện join ồ ạt: thực hiện raid_action và ghi log."""
        guild_id = str(guild.id)
        if int(settings.get("raid_locked") or 0) or guild_id in self.raid_locked_guilds:
            # Đã lockdown từ trước (kể cả sau restart): không snapshot lại, vì
            # snapshot mới sẽ ghi đè trạng thái ĐÃ KHOÁ và làm mất bản gốc.
            self.raid_locked_guilds.add(guild_id)
            return
        if not await self._start_lockdown(guild, settings):
            return
        action = settings.get("raid_action", "lockdown")

        if action == "verify":
            # Tự bật Verify Gate để chặn thành viên mới
            try:
                from database import async_upsert_verify_settings
                await async_upsert_verify_settings(guild_id, enabled=1, hide_channels=1)
            except Exception as exc:
                logger.warning(f"[AutoMod] raid verify action error: {exc}")

        await self._log_automod(
            guild_id, settings, "Anti-Raid",
            tr(await self._reason_lang(guild), "automod.phat_hien_luot_join_trong", count=count),
        )

    async def _start_lockdown(self, guild: discord.Guild, settings: dict) -> bool:
        """Serialize manual, raid and nuke triggers without claiming success early."""
        guild_id = str(guild.id)
        pending = self.__dict__.setdefault('_locking_guilds', set())
        if guild_id in pending or guild_id in self.raid_locked_guilds or settings.get('raid_locked'):
            return False
        if settings.get('raid_snapshot') not in (None, '', '[]', []):
            return False
        pending.add(guild_id)
        try:
            snapshot = await self._lockdown_guild(guild)
            if not json.loads(snapshot):
                return False
            await async_update_automod_settings(guild_id, raid_locked=1, raid_snapshot=snapshot)
            self.raid_locked_guilds.add(guild_id)
            return True
        finally:
            pending.discard(guild_id)

    async def _lockdown_guild(self, guild: discord.Guild) -> str:
        """Snapshot overwrites của @everyone rồi chặn gửi tin trên mọi kênh text."""
        def_role = guild.default_role
        snapshot = []
        for channel in guild.text_channels:
            try:
                current = channel.overwrites_for(def_role)
                original = _ser_overwrite(current)
                updated = discord.PermissionOverwrite(**(original or {}))
                updated.send_messages = False
                await channel.set_permissions(def_role, overwrite=updated, reason="Anti-Raid lockdown")
                snapshot.append({"channel_id": str(channel.id), "overwrite": original})
            except discord.Forbidden:
                logger.warning(f"[AutoMod] Missing perms to lockdown {channel.name}")
            except Exception as exc:
                logger.warning(f"[AutoMod] lockdown error on {channel.name}: {exc}")
        return json.dumps(snapshot, ensure_ascii=False)

    async def _unlock_guild(self, guild: discord.Guild, settings: dict) -> tuple[int, int]:
        """Khôi phục overwrites của @everyone từ snapshot đã lưu."""
        guild_id = str(guild.id)
        raw = settings.get("raid_snapshot") or "[]"
        if isinstance(raw, list):
            snapshot = raw
        else:
            try:
                snapshot = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                snapshot = []
        if not isinstance(snapshot, list):
            snapshot = []
        def_role = guild.default_role
        restored = 0
        failed = 0
        for entry in snapshot:
            if not isinstance(entry, dict):
                failed += 1
                continue
            try:
                channel_id = int(entry.get("channel_id", 0))
            except (TypeError, ValueError):
                failed += 1
                continue
            channel = guild.get_channel(channel_id)
            if channel is None:
                continue
            try:
                original = _deser_overwrite(entry.get("overwrite"))
                await channel.set_permissions(def_role, overwrite=original, reason="Anti-Raid unlock")
                restored += 1
            except discord.Forbidden:
                failed += 1
                logger.warning(f"[AutoMod] Missing perms to unlock {channel.name}")
            except Exception as exc:
                failed += 1
                logger.warning(f"[AutoMod] unlock error on {channel.name}: {exc}")

        if failed:
            # Còn kênh chưa mở được: giữ lockdown + snapshot để lần sau thử lại,
            # tránh trường hợp báo "đã mở khoá" trong khi kênh vẫn bị chặn.
            self.raid_locked_guilds.add(guild_id)
            await async_update_automod_settings(
                guild_id, raid_locked=1,
                raid_snapshot=json.dumps(snapshot, ensure_ascii=False),
            )
            return restored, failed

        self.raid_locked_guilds.discard(guild_id)
        await async_update_automod_settings(guild_id, raid_locked=0, raid_snapshot="[]")
        return restored, 0

    # ══════════════════════════════════════════════════════════════════════════
    # ─── ANTI-NUKE (Chặn xoá role/kênh hàng loạt) ─────────────────────────────
    # ══════════════════════════════════════════════════════════════════════════
    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        await self._on_delete_event(channel.guild, "channel_delete", target_id=str(channel.id))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        await self._on_delete_event(role.guild, "role_delete", target_id=str(role.id))

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        # Guild updates all share a target. Use the actual audit event, never
        # associate a gateway guild change with the most recent editor.
        if entry.action == discord.AuditLogAction.guild_update:
            await self._on_delete_event(entry.guild, 'guild_update', str(entry.guild.id), entry=entry)

    async def _on_delete_event(self, guild: discord.Guild, kind: str, target_id: str | None = None, *, entry=None):
        if not guild or target_id is None:
            return
        guild_id = str(guild.id)

        expected = getattr(self.bot, "_sb_expected_deletes", None)
        if isinstance(expected, dict):
            mono_now = time.monotonic()
            if len(expected) > 500:
                for key in [k for k, exp in list(expected.items()) if exp <= mono_now]:
                    expected.pop(key, None)
            if target_id is not None:
                exp = expected.pop((guild_id, kind, str(target_id)), None)
                if exp is not None and exp > mono_now:
                    return

        if not await async_is_module_enabled(guild_id, "automods"):
            return
        settings = await async_get_automod_settings(guild_id)
        if not settings.get("anti_nuke_enabled"):
            return

        actions = settings.get('nuke_actions', ['channel_delete', 'role_delete', 'guild_update'])
        if not isinstance(actions, list) or kind not in actions:
            return
        action = discord.AuditLogAction[kind]
        if entry is None:
            entry = await self._find_delete_entry(guild, action, target_id)
        if not entry or not self._matches_audit(entry, action, target_id):
            return
        actor = entry.user
        if not actor or actor.bot:
            return

        # Audit timestamps keep a delayed lookup from extending the 10s window.
        now = discord.utils.utcnow()
        cache = self.nuke_cache[guild_id]
        cache[:] = [row for row in cache if (now - row[0]).total_seconds() < 10]
        if any(row[1] == entry.id for row in cache):
            return
        cache.append((entry.created_at, entry.id, actor.id, kind))
        count = sum(uid == actor.id and event == kind for _, _, uid, event in cache)
        if count < int(settings.get('nuke_threshold', 5) or 5):
            return
        timestamp = time.monotonic()
        self.nuke_last_handled = {key: t for key, t in self.nuke_last_handled.items()
                                  if timestamp - t < 20}
        key = (guild_id, actor.id)
        if key in self.nuke_last_handled:
            return
        self.nuke_last_handled[key] = timestamp
        await self._handle_nuke(guild, settings, count, kind, actor)

    async def _handle_nuke(self, guild: discord.Guild, settings: dict, count: int, kind: str, actor):
        guild_id = str(guild.id)
        gs = await self._reason_lang(guild)
        desc = tr(gs, "automod.nuke_event_count", count=count,
                  action=tr(gs, f"automod.anti_nuke_{kind}"),
                  mention=actor.mention, actor_id=actor.id)

        # Miễn trừ chủ server / Admin / role trong `bot_admin_roles`: những người này
        # dọn kênh hợp lệ — ban họ sẽ phá server (và không thể hoàn tác dễ dàng).
        if await self._is_nuke_actor_exempt(guild, actor, settings):
            logger.info(f"[AutoMod] Anti-nuke: {actor} ({actor.id}) thuộc nhóm được miễn trừ — chỉ ghi log.")
            await self._log_automod(
                guild_id, settings, tr(gs, "automod.anti_nuke_mien_tru"),
                desc
            )
            return

        try:
            await guild.ban(actor, reason=f"Anti-Nuke: mass {kind}", delete_message_seconds=0)
            desc += "\n**Hành động:** ⛔ Đã ban."
        except discord.Forbidden:
            try:
                await guild.get_member(actor.id).timeout(timedelta(hours=24), reason=f"Anti-Nuke: mass {kind}")
                desc += "\n**Hành động:** ⏰ Đã timeout 24h (thiếu quyền ban)."
            except (discord.HTTPException, AttributeError):
                desc += "\n**Hành động:** ⚠️ Thiếu quyền ban/timeout."
        except Exception as exc:
            logger.warning(f"[AutoMod] nuke ban error: {exc}")
            desc += "\n**Hành động:** ⚠️ Lỗi khi ban."

        # Bảo vệ: chuyển sang lockdown để chặn thiệt hại tiếp
        if guild_id not in self.raid_locked_guilds and not settings.get("raid_locked"):
            try:
                if await self._start_lockdown(guild, settings):
                    desc += "\n**Bảo vệ:** 🔒 Đã chuyển sang lockdown. Dùng `/automods raidunlock` để mở lại."
            except Exception as exc:
                logger.warning(f"[AutoMod] nuke lockdown error: {exc}")

        await self._log_automod(guild_id, settings, "Anti-Nuke", desc)

    async def _is_nuke_actor_exempt(self, guild: discord.Guild, actor, settings: dict) -> bool:
        """Chủ server / Administrator / role trong `bot_admin_roles` → không xử lý."""
        if actor.id == guild.owner_id:
            return True

        member = guild.get_member(actor.id) if hasattr(guild, "get_member") else None
        if member is None:
            return True  # Cannot establish administrator or role exemptions.

        if member.guild_permissions.administrator:
            return True

        try:
            guild_settings = await async_get_guild_settings(str(guild.id))
        except Exception:
            return True
        raw_admin = guild_settings.get("bot_admin_roles") or "[]"
        try:
            admin_roles = set(raw_admin if isinstance(raw_admin, list) else json.loads(raw_admin))
        except Exception:
            return True

        raw_immune = settings.get("immune_roles") or []
        try:
            immune_roles = set(raw_immune if isinstance(raw_immune, list) else json.loads(raw_immune))
        except Exception:
            return True

        allowed = {str(r) for r in admin_roles} | {str(r) for r in immune_roles}
        if allowed & {str(r.id) for r in member.roles}:
            return True
        return False

    @staticmethod
    def _matches_audit(entry, action, target_id):
        created = getattr(entry, 'created_at', None)
        return (getattr(entry, 'action', None) == action and getattr(entry, 'id', None)
                and str(getattr(getattr(entry, 'target', None), 'id', None)) == str(target_id)
                and getattr(entry, 'user', None) and created and created.tzinfo
                and 0 <= (discord.utils.utcnow() - created).total_seconds() < 10)

    async def _find_delete_entry(self, guild, action, target_id):
        # Audit records may appear after gateway deletes. Retry once, then skip.
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(0.75)
            try:
                async for entry in guild.audit_logs(limit=50, action=action):
                    if self._matches_audit(entry, action, target_id):
                        return entry
            except discord.Forbidden:
                break
            except Exception as exc:
                logger.warning(f"[AutoMod] audit_log fetch error: {exc}")
                break
        return None

    async def _log_automod(self, guild_id: str, settings: dict, title: str, desc: str):
        log_channel_id = settings.get("log_channel_id")
        if not log_channel_id:
            return
        guild = self.bot.get_guild(int(guild_id))
        if not guild:
            return
        channel = guild.get_channel(int(log_channel_id))
        if not isinstance(channel, discord.TextChannel):
            return
        embed = discord.Embed(
            title=embed_title("zb_cat_automod", f"🛡️ {title}"),
            description=desc,
            color=config.COLOR_ERROR,
            timestamp=datetime.now(timezone.utc),
        )
        try:
            await channel.send(embed=embed)
        except discord.Forbidden:
            pass

    # ─── Commands ──────────────────────────────────────────────────────────────

    @commands.hybrid_group(name="automods", description="Quản lý hệ thống tự động bảo vệ (Automods)")
    @app_commands.default_permissions(manage_guild=True)
    @checks.is_bot_admin()
    async def automods(self, ctx: commands.Context):
        pass

    @automods.command(name="show", description="Xem cấu hình Automods hiện tại")
    @app_commands.default_permissions(manage_guild=True)
    @checks.is_bot_admin()
    async def show(self, ctx: commands.Context):
        guild_id = str(ctx.guild.id)
        is_active = await async_is_module_enabled(guild_id, "automods")
        settings = await async_get_automod_settings(guild_id)
        s = await async_get_guild_settings(guild_id)
        
        status_str = tr(s, "automod.active") if is_active else tr(s, "automod.inactive")
        
        embed = discord.Embed(
            title=embed_title("zb_cat_automod", tr(s, "automod.show_title", guild=ctx.guild.name)),
            description=tr(s, "automod.show_desc", status=status_str),
            color=config.COLOR_INFO,
            timestamp=datetime.now(timezone.utc)
        )
        
        # Modules
        on_txt = tr(s, "automod.on")
        off_txt = tr(s, "automod.off")
        spam = on_txt if settings.get("spam_enabled") else off_txt
        bw = on_txt if settings.get("bad_words_enabled") else off_txt
        lnk = on_txt if settings.get("links_enabled") else off_txt
        inv = on_txt if settings.get("anti_invite_enabled") else off_txt
        caps = on_txt if settings.get("anti_caps_enabled") else off_txt
        ment = on_txt if settings.get("anti_mentions_enabled") else off_txt
        raid = on_txt if settings.get("anti_raid_enabled") else off_txt
        nuke = on_txt if settings.get("anti_nuke_enabled") else off_txt
        raid_action = settings.get("raid_action", "lockdown")

        embed.add_field(
            name=tr(s, "automod.sec_features"),
            value=f"**{tr(s, 'automod.feat_spam')}:** {spam} | **{tr(s, 'automod.feat_badwords')}:** {bw} | **{tr(s, 'automod.feat_links')}:** {lnk}\n"
                  f"**{tr(s, 'automod.feat_invite')}:** {inv} | **{tr(s, 'automod.feat_caps')}:** {caps} | **{tr(s, 'automod.feat_mentions')}:** {ment}\n"
                  f"**🚨 Anti-Raid:** {raid} | **💥 Anti-Nuke:** {nuke}",
            inline=False
        )

        if settings.get("anti_raid_enabled") or settings.get("anti_nuke_enabled"):
            raid_locked = settings.get("raid_locked")
            embed.add_field(
                name=tr(s, "automod.bao_ve_server"),
                value=tr(s, "automod.raid_action_nguong_join_60s", raid_action=raid_action, get=settings.get('raid_join_per_window', 5), p5=tr(s, 'automod.dang_lockdown') if raid_locked else tr(s, 'automod.binh_thuong')),
                inline=False,
            )
        
        # Filters
        bw_list = settings.get("bad_words", [])
        bl_list = settings.get("blacklist_links", [])
        wl_list = settings.get("whitelist_links", [])
        
        embed.add_field(
            name=tr(s, "automod.sec_filters"),
            value=f"{tr(s, 'automod.bad_words_cnt', cnt=len(bw_list))}\n"
                  f"{tr(s, 'automod.bl_links_cnt', cnt=len(bl_list))}\n"
                  f"{tr(s, 'automod.wl_links_cnt', cnt=len(wl_list))}",
            inline=False
        )
        
        # Logs
        none_txt = tr(s, "automod.none")
        log_ch = f"<#{settings.get('log_channel_id')}>" if settings.get("log_channel_id") else none_txt
        notif_role = f"<@&{settings.get('notify_role_id')}>" if settings.get("notify_role_id") else none_txt
        
        embed.add_field(
            name=tr(s, "automod.sec_notif"),
            value=f"{tr(s, 'automod.log_ch_label', ch=log_ch)}\n"
                  f"{tr(s, 'automod.role_tag_label', role=notif_role)}",
            inline=False
        )
        
        await ctx.send(embed=embed)

    @automods.command(name="raidlock", description="Khoá server (lockdown) để chặn raid/nuke")
    @app_commands.default_permissions(manage_guild=True)
    @checks.is_bot_admin()
    async def raidlock(self, ctx: commands.Context):
        # Slash: defer ngay trước I/O chậm (mỗi kênh trong lockdown) để ACK
        # trong 3 giây, tránh 10062 Unknown interaction. Prefix không có
        # interaction nên defer là no-op; ephemeral vẫn giữ qua followup.
        if getattr(ctx, "interaction", None) is not None:
            await ctx.defer(ephemeral=True)
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        settings = await async_get_automod_settings(guild_id)

        if guild_id in self.raid_locked_guilds or settings.get("raid_locked"):
            await ctx.send(tr(gs, "automod.server_dang_o_trang_thai"), ephemeral=True)
            return

        if not await self._start_lockdown(ctx.guild, settings):
            await ctx.send(tr(gs, "common.error_occurred"), ephemeral=True)
            return
        await ctx.send(tr(gs, "automod.da_chuyen_server_sang_lockdown"), ephemeral=True)

    @automods.command(name="raidunlock", description="Mở khóa server sau lockdown, khôi phục overwrites")
    @app_commands.default_permissions(manage_guild=True)
    @checks.is_bot_admin()
    async def raidunlock(self, ctx: commands.Context):
        # Cùng đường với raidlock: defer sớm trên slash trước khi duyệt
        # snapshot và set_permissions từng kênh; prefix không defer.
        if getattr(ctx, "interaction", None) is not None:
            await ctx.defer(ephemeral=True)
        gs = await async_get_guild_settings(str(ctx.guild.id)) if ctx.guild else None
        guild_id = str(ctx.guild.id)
        settings = await async_get_automod_settings(guild_id)

        restored, failed = await self._unlock_guild(ctx.guild, settings)
        if failed:
            await ctx.send(
                tr(gs, "automod.mo_khoa_chua_tron_ven", restored=restored),
                ephemeral=True,
            )
        else:
            await ctx.send(
                tr(gs, "automod.da_mo_khoa_server_khoi", restored=restored),
                ephemeral=True,
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(Automod(bot))

