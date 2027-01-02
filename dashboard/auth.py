"""
auth.py — Discord OAuth2 helpers for the Flask dashboard.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import copy
from concurrent.futures import ThreadPoolExecutor
import ipaddress
import logging
import socket
import threading
import time
from urllib.parse import urlencode, urlparse, urljoin
import re

import requests
import config
from cache import cache  # RAM Cache dùng chung toàn hệ thống (RLock + TTL + LRU, cache.py)

try:
    from bot.server_builder_engine import (
        ALL_KNOWN_PERMISSIONS_MASK,
        PERMISSION_BITS,
        normalize_role_permissions,
        permissions_to_bitfield,
    )
except (ImportError, ModuleNotFoundError):
    from server_builder_engine import (
        ALL_KNOWN_PERMISSIONS_MASK,
        PERMISSION_BITS,
        normalize_role_permissions,
        permissions_to_bitfield,
    )

# Cung ten với dashboard/extensions.py de log van tung ra cung kenh. Khong import
# logger tu extensions (vong tron dependency khong can thiet chi vi mot line log).
logger = logging.getLogger("BotV2.Dashboard")

# Permissions bits
MANAGE_GUILD = 0x20
ADMINISTRATOR = 0x8
MANAGE_CHANNELS = 0x10
MANAGE_ROLES = 0x10000000

# TTL làm mới danh sách guild trong session (giây) — chống session cũ sau khi
# user bị thu hồi quyền MANAGE_GUILD trên Discord.
SESSION_GUILD_TTL = 15 * 60

# TTL cache danh sách kênh của guild (giây) — dùng cho kiểm tra quyền sở hữu kênh.
_CHANNEL_CACHE_TTL = 300
_channel_cache: dict = {}  # guild_id -> (timestamp, set_of_channel_ids)


def get_oauth2_url(state: str = "") -> str:
    """Build the Discord OAuth2 authorization URL (kèm state chống Login CSRF)."""
    params = {
        "client_id":     config.CLIENT_ID,
        "redirect_uri":  config.REDIRECT_URI,
        "response_type": "code",
        "scope":         config.OAUTH2_SCOPES,
    }
    if state:
        params["state"] = state
    return f"{config.OAUTH2_AUTH_URL}?{urlencode(params)}"


def exchange_code(code: str) -> dict:
    """Exchange authorization code for an access token."""
    data = {
        "client_id":     config.CLIENT_ID,
        "client_secret": config.CLIENT_SECRET,
        "grant_type":    "authorization_code",
        "code":          code,
        "redirect_uri":  config.REDIRECT_URI,
    }
    resp = requests.post(
        config.OAUTH2_TOKEN_URL,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


# ─── OAuth access-token vault (token thật KHÔNG nằm trong session cookie) ──────
# Flask chỉ KÝ session cookie chứ không mã hóa nội dung. Trước đây `access_token`
# được nhét thẳng vào session, nghĩa là bearer token của người dùng nằm trong cookie
# jar (và mọi bản sao cookie: log proxy, backup trình duyệt, máy dùng chung) suốt
# SESSION_LIFETIME_DAYS = 7 ngày, và `/logout` chỉ xóa phía mình chứ không thu hồi
# trên Discord. Giờ cookie chỉ mang một con trỏ ngẫu nhiên.
_token_vault: dict = {}          # token_id -> (access_token, expires_at)
_token_lock = threading.Lock()
_TOKEN_VAULT_TTL = 7 * 24 * 3600


def store_access_token(access_token: str) -> str:
    """Lưu token vào bộ nhớ tiến trình, trả về id ngẫu nhiên để nhét vào session."""
    import secrets as _secrets

    token_id = _secrets.token_urlsafe(16)
    expires_at = time.time() + _TOKEN_VAULT_TTL
    with _token_lock:
        now = time.time()
        for stale in [k for k, (_, exp) in _token_vault.items() if exp < now]:
            _token_vault.pop(stale, None)
        _token_vault[token_id] = (access_token, expires_at)
    return token_id


def drop_access_token(token_id: str = None) -> None:
    """Xóa token khỏi vault; không truyền id thì xóa theo phiên hiện tại."""
    from flask import session

    with _token_lock:
        if token_id is None:
            token_id = session.pop("oauth_token_id", None)
        if token_id:
            _token_vault.pop(token_id, None)


def get_access_token() -> str:
    """Token của phiên hiện tại, hoặc "" nếu chưa đăng nhập / hết hạn / restart dashboard."""
    from flask import session

    token_id = session.get("oauth_token_id")
    if not token_id:
        return ""
    with _token_lock:
        entry = _token_vault.get(token_id)
    if not entry:
        return ""
    token, expires_at = entry
    if expires_at < time.time():
        drop_access_token(token_id)
        return ""
    return token


def revoke_access_token() -> bool:
    """Báo Discord thu hồi access token khi logout — token đánh cắp sẽ vô dụng ngay."""
    token = get_access_token()
    try:
        if not token or not config.CLIENT_SECRET:
            return False
        requests.post(
            "https://discord.com/api/oauth2/token/revoke",
            data={
                "token": token,
                "client_id": config.CLIENT_ID,
                "client_secret": config.CLIENT_SECRET,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=10,
        )
        return True
    except Exception:
        return False
    finally:
        drop_access_token()


def get_user(access_token: str) -> dict:
    """Fetch current user from Discord API (thu gọn tối đa để giữ session cookie < 1KB)."""
    resp = requests.get(
        f"{config.DISCORD_API_BASE}/users/@me",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    resp.raise_for_status()
    raw = resp.json()
    return {
        "id": str(raw.get("id", "")),
        "username": str(raw.get("username", "")),
        "global_name": raw.get("global_name"),
        "avatar": raw.get("avatar"),
    }


def get_user_guilds(access_token: str) -> list:
    """Fetch guilds the user is in."""
    resp = requests.get(
        f"{config.DISCORD_API_BASE}/users/@me/guilds",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()


_bot_guilds_cache_box = {"ts": 0.0, "data": []}
_BOT_GUILDS_CACHE_TTL = 120.0
_bot_guilds_lock = threading.Lock()

def get_bot_guilds() -> list:
    """Fetch guilds the bot is in (using bot token), cached 120s with thread lock."""
    with _bot_guilds_lock:
        now = time.time()
        if _bot_guilds_cache_box["data"] and (now - _bot_guilds_cache_box["ts"] < _BOT_GUILDS_CACHE_TTL):
            return _bot_guilds_cache_box["data"]

        try:
            resp = requests.get(
                f"{config.DISCORD_API_BASE}/users/@me/guilds",
                headers={"Authorization": f"Bot {config.TOKEN}"},
                timeout=5,
            )
            if resp.ok:
                data = resp.json()
                _bot_guilds_cache_box["ts"] = time.time()
                _bot_guilds_cache_box["data"] = data
                return data
        except Exception as e:
            logger.warning("Lỗi fetch bot guilds từ Discord API: %s", e)

        return _bot_guilds_cache_box["data"]

_MEMBER_ROLES_TTL = 60.0
_member_roles_cache: dict = {}  # (guild_id, user_id) -> (timestamp, list_of_roles)
# Lock chỉ bảo vệ đọc/ghi dict cache (không giữ trong lúc gọi mạng).
_member_roles_cache_lock = threading.Lock()
# Single-flight theo từng (guild_id, user_id): request đầu tiên fetch Discord, các
# request đồng thời cùng key chờ rồi đọc lại cache (tránh thundering herd / 429).
_member_roles_fetch_locks: dict = {}
_member_roles_fetch_locks_guard = threading.Lock()
# Các lock luôn được dùng qua `with ...:` nên exception bên trong vẫn tự nhả lock;
# mỗi key có lock riêng, không có lock toàn cục nào bị giữ trong lúc gọi mạng.


def _member_roles_fetch_lock(cache_key) -> threading.Lock:
    with _member_roles_fetch_locks_guard:
        lock = _member_roles_fetch_locks.get(cache_key)
        if lock is None:
            if len(_member_roles_fetch_locks) > 500:
                _member_roles_fetch_locks.clear()
            lock = threading.Lock()
            _member_roles_fetch_locks[cache_key] = lock
        return lock


def _member_roles_cache_get(cache_key, *, now):
    """Trả (cached_entry, fresh); tự dọn entry hết hạn khi cache vượt 500 mục."""
    with _member_roles_cache_lock:
        cached = _member_roles_cache.get(cache_key)
        if cached and now - cached[0] < _MEMBER_ROLES_TTL:
            return cached, True
        if len(_member_roles_cache) > 500:
            expired = [k for k, v in _member_roles_cache.items() if now - v[0] >= _MEMBER_ROLES_TTL]
            for key in expired:
                del _member_roles_cache[key]
        return cached, False


def _member_roles_cache_put(cache_key, now, roles) -> None:
    with _member_roles_cache_lock:
        _member_roles_cache[cache_key] = (now, roles)


def get_member_roles(guild_id: str, user_id: str) -> list:
    """Fetch member's role IDs from a guild using the bot token (cached 60s)."""
    cache_key = (str(guild_id), str(user_id))
    cached, fresh = _member_roles_cache_get(cache_key, now=time.time())
    if fresh:
        return cached[1]

    with _member_roles_fetch_lock(cache_key):
        now = time.time()
        cached, fresh = _member_roles_cache_get(cache_key, now=now)
        if fresh:
            return cached[1]
        try:
            resp = requests.get(
                f"{config.DISCORD_API_BASE}/guilds/{guild_id}/members/{user_id}",
                headers={"Authorization": f"Bot {config.TOKEN}"},
                timeout=5,
            )
            if not resp.ok:
                return cached[1] if cached else []
            data = resp.json()
            roles = data.get("roles", [])
            _member_roles_cache_put(cache_key, now, roles)
            return roles
        except Exception:
            return cached[1] if cached else []


def get_member_roles_strict(guild_id: str, user_id: str, *, bypass_cache: bool = False) -> list[str] | None:
    """Fetch member's role IDs via Discord REST; fail-closed (returns None on error)."""
    gid = str(guild_id or "").strip()
    uid = str(user_id or "").strip()
    token = str(getattr(config, "TOKEN", "") or "").strip()
    if not gid.isdigit() or not uid.isdigit() or not token:
        return None

    cache_key = (gid, uid)
    cached, fresh = _member_roles_cache_get(cache_key, now=time.time())
    if fresh and not bypass_cache:
        return [str(r) for r in cached[1]]

    with _member_roles_fetch_lock(cache_key):
        now = time.time()
        cached, fresh = _member_roles_cache_get(cache_key, now=now)
        if fresh and not bypass_cache:
            return [str(r) for r in cached[1]]
        try:
            resp = requests.get(
                f"{config.DISCORD_API_BASE}/guilds/{gid}/members/{uid}",
                headers={"Authorization": f"Bot {token}"},
                timeout=5,
            )
            if not resp.ok:
                return None
            data = resp.json()
            if not isinstance(data, dict):
                return None
            raw_roles = data.get("roles")
            if not isinstance(raw_roles, list):
                return None
            roles = [str(r) for r in raw_roles if r is not None and str(r).strip()]
            _member_roles_cache_put(cache_key, now, roles)
            return list(roles)
        except Exception:
            return None


_MEMBER_IDS_TTL = 300.0
_member_ids_cache: dict[str, tuple[float, list[str]]] = {}


def get_guild_member_ids(guild_id: str) -> list[str] | None:
    """Danh sách member id của guild (bot token, cache 5 phút).

    Trả None nếu Discord API lỗi để caller fallback thay vì hiển thị 0 sai.
    """
    now = time.time()
    gid = str(guild_id)
    cached = _member_ids_cache.get(gid)
    if cached and now - cached[0] < _MEMBER_IDS_TTL:
        return cached[1]

    ids: list[str] = []
    after = None
    try:
        for _ in range(10):  # tối đa 10k member; đủ cho bot cộng đồng
            params = {"limit": "1000"}
            if after:
                params["after"] = after
            resp = requests.get(
                f"{config.DISCORD_API_BASE}/guilds/{gid}/members",
                headers={"Authorization": f"Bot {config.TOKEN}"},
                params=params,
                timeout=5,
            )
            if not resp.ok:
                return cached[1] if cached else None
            data = resp.json()
            if not isinstance(data, list) or not data:
                break
            for member in data:
                uid = (member.get("user") or {}).get("id")
                if uid:
                    ids.append(str(uid))
            if len(data) < 1000:
                break
            after = data[-1].get("user", {}).get("id")
            if not after:
                break
    except Exception as exc:
        logger.warning("Lỗi fetch guild members %s: %s", gid, exc)
        return cached[1] if cached else None

    _member_ids_cache[gid] = (now, ids)
    return ids


def get_guild_icon_url(guild_id: str | None, icon_hash: str | None) -> str | None:
    """Xây dựng Discord CDN URL an toàn cho Server Icon, validate chặt chống injection."""
    if not guild_id or not icon_hash:
        return None
    s_id = str(guild_id).strip()
    s_icon = str(icon_hash).strip()
    if not s_id.isdigit():
        return None
    if not re.match(r"^[a-zA-Z0-9_]+$", s_icon):
        return None
    ext = "gif" if s_icon.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/icons/{s_id}/{s_icon}.{ext}"


def get_manageable_guilds(access_token: str) -> list:
    """
    Return guilds where:
    - The user has MANAGE_GUILD permission, AND
    - The bot is present in that guild.
    Each guild dict gets an extra 'bot_in_guild' key.
    Giới hạn tối đa 15 guild và làm sạch trường dữ liệu để cookie Flask luôn < 1.5KB.
    """
    user_guilds = get_user_guilds(access_token)
    bot_guild_ids = {g["id"] for g in get_bot_guilds()}

    result = []
    for g in user_guilds:
        perms = int(g.get("permissions", 0))
        if perms & MANAGE_GUILD:
            raw_id = str(g.get("id", "")).strip()
            if not raw_id.isdigit():
                continue
            raw_icon = g.get("icon")
            clean_icon = str(raw_icon).strip() if (raw_icon and re.match(r"^[a-zA-Z0-9_]+$", str(raw_icon).strip())) else None

            result.append({
                "id": raw_id,
                "name": str(g.get("name", "Server"))[:25],
                "icon": clean_icon,
                "bot_in_guild": raw_id in bot_guild_ids,
                "owner": bool(g.get("owner", False)),
            })
            if len(result) >= 15:
                break
    return result


def get_avatar_url(user: dict) -> str:
    """Build Discord CDN avatar URL for a user dict."""
    uid   = user.get("id", "")
    avatar = user.get("avatar")
    if avatar:
        ext = "gif" if avatar.startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{uid}/{avatar}.{ext}?size=256"
    disc = int(user.get("discriminator", 0) or 0)
    return f"https://cdn.discordapp.com/embed/avatars/{disc % 5}.png"


# ─── Guild channel ownership guard (chống IDOR cross-server, P0.4) ─────────────

def _local_guild_channel_snapshot(guild_id: str) -> dict | None:
    """Đọc toàn bộ kênh đã cache cục bộ kèm loại kênh (voice/category/text).

    Bảng ``guild_channels`` do bot đồng bộ có đủ mọi loại kênh; KHÔNG dùng
    ``db.get_guild_channels`` ở đây vì hàm đó chỉ trả kênh chữ (type=0) — dùng
    nó làm fallback sẽ biến Hub voice/danh mục thành "không hợp lệ" và xóa mất
    lựa chọn đang lưu khi Discord gián đoạn.
    """
    try:
        import database as db

        with db._connect_sync() as conn:
            rows = conn.execute(
                "SELECT channel_id, channel_type FROM guild_channels WHERE guild_id = ?",
                (str(guild_id),),
            ).fetchall()
    except Exception:
        return None

    snapshot: dict[str, int] = {}
    for row in rows:
        try:
            channel_id = str(row[0])
            channel_type = int(row[1]) if row[1] is not None else None
        except (TypeError, ValueError):
            continue
        if channel_id and channel_type is not None:
            snapshot[channel_id] = channel_type
    return snapshot


def _local_channel_fallback(guild_id: str, now: float) -> set | None:
    """Fallback cục bộ chỉ khi dữ liệu đủ loại kênh cần thiết.

    Nếu cache cục bộ thiếu hẳn một loại (text/voice/category), coi như KHÔNG
    xác minh được (trả None → _safe_channel ném VerificationUnavailable và
    dừng lưu) thay vì để lựa chọn hợp lệ bị coi là ID lạ rồi ghi đè thành rỗng.
    """
    local = _local_guild_channel_snapshot(guild_id)
    if not local:
        return None
    types = set(local.values())
    if not {0, 2, 4}.issubset(types):
        return None
    ids = set(local)
    _channel_cache[guild_id] = (now, ids)
    return ids


def get_guild_channel_ids(guild_id: str) -> set | None:
    """
    Lấy tập hợp channel_id HỢP LỆ của một guild (kênh text/voice/category),
    xác thực trực tiếp qua Discord REST bằng bot token (authoritative),
    cache ngắn 5 phút để không spam API.

    Trả về None nếu không gọi được Discord API (mạng/token lỗi) hoặc dữ liệu
    dự phòng cục bộ thiếu loại kênh — caller nên fail-closed (từ chối) trong
    trường hợp đó cho các hành động nhạy cảm.
    """
    now = time.time()
    cached = _channel_cache.get(guild_id)
    if cached and now - cached[0] < _CHANNEL_CACHE_TTL:
        return cached[1]

    try:
        resp = requests.get(
            f"{config.DISCORD_API_BASE}/guilds/{guild_id}/channels",
            headers={"Authorization": f"Bot {config.TOKEN}"},
            timeout=10,
        )
        if not resp.ok:
            return _local_channel_fallback(guild_id, now)
        ids = {str(c["id"]) for c in resp.json()}
        _channel_cache[guild_id] = (now, ids)
        return ids
    except Exception:
        return _local_channel_fallback(guild_id, now)


def channel_belongs_to_guild(guild_id: str, channel_id) -> bool:
    """True chỉ khi channel_id tồn tại VÀ thuộc đúng guild_id (fail-closed)."""
    if not channel_id:
        return False
    ids = get_guild_channel_ids(str(guild_id))
    if ids is None:
        return False  # không xác thực được → từ chối (an toàn)
    return str(channel_id) in ids


def invalidate_guild_channel_cache(guild_id: str) -> None:
    """Xóa cache kênh của guild (gọi sau khi bot đồng bộ lại danh sách kênh)."""
    _channel_cache.pop(str(guild_id), None)


# ─── Cache danh sách role của guild (tránh gọi REST mỗi lần mở trang) ──────────

_GUILD_ROLES_TTL = 300.0
_guild_roles_cache: dict = {}  # guild_id -> (timestamp, list_of_role_dicts)


def _normalize_db_role(row: dict) -> dict:
    """Chuẩn hoá 1 dòng bảng guild_roles về đúng dạng payload role của Discord REST."""
    color = row.get("color_hex")
    if isinstance(color, str):
        color = color.strip().removeprefix("#")
        color = int(color, 16) if re.fullmatch(r"[0-9a-fA-F]{6}", color) else 0
    if type(color) is not int or not 0 <= color <= 0xFFFFFF:
        color = 0
    return {
        "id": str(row.get("role_id") or row.get("id") or ""),
        "name": row.get("role_name") or row.get("name") or "",
        "color": color,
        "position": row.get("position") or 0,
        "permissions": row.get("permissions"),
        "hoist": bool(row.get("hoist", False)),
        "mentionable": bool(row.get("mentionable", False)),
        "managed": bool(row.get("managed", False)),
        "is_everyone": bool(row.get("is_everyone", False)),
    }


def get_guild_roles(guild_id: str, include_everyone: bool = False) -> list:
    """
    Lấy danh sách role của guild qua Discord REST (bot token), cache 5 phút.

    Dedupe tải cho Termux: trước đây mỗi lần mở /tickets và /reactionroles là
    một request REST 5s giữ 1 trong 4 thread của waitress.

    Fallback (khi REST lỗi hoặc chưa có token): bảng guild_roles do bot đồng bộ,
    đã được chuẩn hoá về cùng dạng dict (id/name/color/position) để template dùng
    chung một đường.
    """
    global _guild_roles_cache
    gid = str(guild_id)
    now = time.time()

    cached = _guild_roles_cache.get(gid)
    if cached and now - cached[0] < _GUILD_ROLES_TTL:
        return cached[1]

    # Dọn cache hết hạn khi vượt ngưỡng (không để dict phình mãi trên máy 6GB).
    if len(_guild_roles_cache) > 200:
        _guild_roles_cache = {
            k: v for k, v in _guild_roles_cache.items() if now - v[0] < _GUILD_ROLES_TTL
        }

    roles: list = []
    try:
        if config.TOKEN:
            resp = requests.get(
                f"{config.DISCORD_API_BASE}/guilds/{gid}/roles",
                headers={"Authorization": f"Bot {config.TOKEN}"},
                timeout=5,
            )
            if resp.ok:
                roles = [
                    r for r in resp.json()
                    if include_everyone or r.get("name") != "@everyone"
                ]
    except Exception:
        roles = []

    if not roles:
        try:
            import database as db
            roles = []
            for r in (db.get_guild_roles(gid) or []):
                norm = _normalize_db_role(r)
                if norm.get("permissions") is None and not (
                    norm["hoist"] or norm["mentionable"] or norm["managed"] or norm["is_everyone"]
                ):
                    norm = {
                        "id": norm["id"],
                        "name": norm["name"],
                        "color": norm["color"],
                        "position": norm["position"],
                    }
                roles.append(norm)
            if not include_everyone:
                roles = [r for r in roles if r.get("name") != "@everyone"]
        except Exception:
            roles = []

    if roles:
        _guild_roles_cache[gid] = (now, roles)
    return roles


def invalidate_guild_roles_cache(guild_id: str) -> None:
    """Xóa cache role của guild (gọi sau khi bot đồng bộ lại danh sách role)."""
    _guild_roles_cache.pop(str(guild_id), None)


# ─── Cache emoji tùy chỉnh của guild (bộ chọn emoji ở trang Reaction Roles) ────

_GUILD_EMOJIS_TTL = 300  # giây — RAM Cache dùng chung (cache.py) tự dọn theo TTL + LRU
_guild_emojis_fetch_lock = threading.Lock()  # single-flight toàn cục (xem docstring)
# Chỉ nhận emoji đúng định dạng Discord (ID số + tên [A-Za-z0-9_]) — dữ liệu này
# được render thẳng vào DOM/CDN URL phía client nên không nhận định dạng lạ.
_EMOJI_ID_DIGITS_RE = re.compile(r"[0-9]{1,32}")
_EMOJI_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


def get_guild_emojis(guild_id: str) -> list:
    """
    Lấy danh sách emoji tùy chỉnh của guild qua Discord REST (bot token).

    Lưu cache trong RAM Cache dùng chung toàn hệ thống (``cache.py`` — RLock +
    TTL + LRU + dọn định kỳ) thay vì tự quản dict: không lock thủ công lúc
    đọc/ghi, không rò rỉ bộ nhớ, hết hạn tự thu hồi sau ``_GUILD_EMOJIS_TTL``.

    Bảo mật: hàm read-only, KHÔNG tự xác thực quyền người dùng — mọi call-site
    bắt buộc đứng sau ``@guild_access_required``/``_require_guild_access`` (hiện
    chỉ có route ``server_reactionroles``, đã guard). Token bot chỉ nằm trong
    header Authorization gửi thẳng Discord — không ghi log; mọi exception được
    nuốt gọn và trả [] nên không có đường rò rỉ token qua thông báo lỗi.

    Single-flight: MỘT lock module-level duy nhất — tại mỗi thời điểm chỉ một
    thread được gọi Discord khi cache miss; các request đồng thời khác chờ lock
    rồi double-check cache và dùng lại kết quả (không bắn trùng request —
    thundering herd). Không dict lock per-guild (không clear/leak/race khi tạo
    lock), không lồng nhiều lock của module khác (không deadlock, giữ được
    nguyên tắc "một lock một tác vụ" — không phụ thuộc state của Server Builder).

    Không chặn trang lâu: timeout REST ngắn (3s) + cache 5 phút + bọc lỗi an toàn
    (REST lỗi/timeout/chưa có token → trả [] để trang vẫn render bình thường).
    """
    gid = str(guild_id)
    cache_key = f"guild_emojis:{gid}"

    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    with _guild_emojis_fetch_lock:
        cached = cache.get(cache_key)  # double-check sau khi chờ lock
        if cached is not None:
            return cached

        emojis: list = []
        try:
            if config.TOKEN:
                resp = requests.get(
                    f"{config.DISCORD_API_BASE}/guilds/{gid}/emojis",
                    headers={"Authorization": f"Bot {config.TOKEN}"},
                    timeout=3,
                )
                if resp.ok:
                    emojis = [
                        {
                            "id": str(item.get("id") or ""),
                            "name": str(item.get("name") or ""),
                            "animated": bool(item.get("animated")),
                        }
                        for item in resp.json()
                        if _EMOJI_ID_DIGITS_RE.fullmatch(str(item.get("id") or ""))
                        and _EMOJI_NAME_RE.fullmatch(str(item.get("name") or ""))
                    ]
        except Exception:
            emojis = []

        if emojis:
            cache.set(cache_key, emojis, ttl=_GUILD_EMOJIS_TTL)
        else:
            # Negative-cache kết quả rỗng NGẮN (60s): guild không có emoji hoặc
            # guild_id lạ bị gọi lặp cũng chỉ tốn tối đa 1 request Discord/phút
            # thay vì mỗi lần mở trang một request (chống lạm dụng/làm nghẽn).
            cache.set(cache_key, emojis, ttl=60)
        return emojis


def invalidate_guild_emojis_cache(guild_id: str) -> None:
    """Xóa cache emoji của guild (RAM Cache dùng chung)."""
    cache.delete(f"guild_emojis:{guild_id}")


# ─── Live Server Builder structure (Discord REST, short TTL) ──────────────────

_SERVER_BUILDER_TREE_TTL = 30.0
_SERVER_BUILDER_TREE_CACHE_MAX = 100
_server_builder_tree_cache: dict[str, tuple[float, dict]] = {}
_server_builder_tree_lock = threading.Lock()
_server_builder_guild_locks: dict[str, threading.Lock] = {}
_bot_identity_cache: dict[str, object] = {"ts": 0.0, "id": ""}


def _discord_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _get_bot_user_id(headers: dict) -> str:
    configured = str(getattr(config, "CLIENT_ID", "") or "").strip()
    if configured.isdigit() and int(configured) > 0:
        return configured

    now = time.time()
    cached_id = str(_bot_identity_cache.get("id") or "")
    cached_ts = _bot_identity_cache.get("ts", 0.0)
    if not isinstance(cached_ts, (int, float)):
        cached_ts = 0.0
    if cached_id and now - cached_ts < 300:
        return cached_id
    try:
        resp = requests.get(
            f"{config.DISCORD_API_BASE}/users/@me", headers=headers, timeout=5
        )
        if resp.ok:
            user_id = str((resp.json() or {}).get("id") or "")
            if user_id.isdigit() and int(user_id) > 0:
                _bot_identity_cache.update(ts=now, id=user_id)
                return user_id
    except Exception as exc:
        logger.warning("Lỗi fetch bot identity từ Discord API: %s", exc)
    return cached_id if cached_id.isdigit() else ""


def get_guild_live_structure(guild_id: str, *, force_refresh: bool = False) -> dict | None:
    """Return an authoritative, short-lived Discord channel/role snapshot."""
    gid = str(guild_id).strip()
    token = str(getattr(config, "TOKEN", "") or "").strip()
    if not gid.isdigit() or not token:
        return None

    with _server_builder_tree_lock:
        if not force_refresh:
            now = time.time()
            cached = _server_builder_tree_cache.get(gid)
            if cached and now - cached[0] < _SERVER_BUILDER_TREE_TTL:
                return copy.deepcopy(cached[1])
        guild_lock = _server_builder_guild_locks.get(gid)
        if guild_lock is None:
            if len(_server_builder_guild_locks) >= _SERVER_BUILDER_TREE_CACHE_MAX:
                _server_builder_guild_locks.clear()
            guild_lock = threading.Lock()
            _server_builder_guild_locks[gid] = guild_lock

    with guild_lock:
        if force_refresh:
            with _server_builder_tree_lock:
                _server_builder_tree_cache.pop(gid, None)
        else:
            with _server_builder_tree_lock:
                now = time.time()
                cached = _server_builder_tree_cache.get(gid)
                if cached and now - cached[0] < _SERVER_BUILDER_TREE_TTL:
                    return copy.deepcopy(cached[1])

        headers = {"Authorization": f"Bot {token}"}
        bot_user_id = _get_bot_user_id(headers)

        def _fetch(url: str):
            return requests.get(url, headers=headers, timeout=3.5)

        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                fut_channels = pool.submit(_fetch, f"{config.DISCORD_API_BASE}/guilds/{gid}/channels")
                fut_roles = pool.submit(_fetch, f"{config.DISCORD_API_BASE}/guilds/{gid}/roles")
                fut_guild = pool.submit(_fetch, f"{config.DISCORD_API_BASE}/guilds/{gid}")
                fut_member = (
                    pool.submit(_fetch, f"{config.DISCORD_API_BASE}/guilds/{gid}/members/{bot_user_id}")
                    if bot_user_id
                    else None
                )

                channels_resp = fut_channels.result(timeout=4.0)
                roles_resp = fut_roles.result(timeout=4.0)
                if not channels_resp.ok or not roles_resp.ok:
                    return None
                channels = channels_resp.json()
                raw_roles = roles_resp.json()
                if not isinstance(channels, list) or not isinstance(raw_roles, list):
                    return None

                guild_features: list[str] = []
                premium_tier = 0
                guild_owner_id = ""
                try:
                    guild_resp = fut_guild.result(timeout=4.0)
                    if guild_resp.ok:
                        guild_data = guild_resp.json() or {}
                        features = guild_data.get("features") or []
                        if isinstance(features, list):
                            guild_features = [str(item) for item in features]
                        premium_tier = _discord_int(guild_data.get("premium_tier"), 0)
                        guild_owner_id = str(guild_data.get("owner_id") or "")
                except Exception:
                    pass

                bot_member = None
                if fut_member is not None:
                    try:
                        member_resp = fut_member.result(timeout=4.0)
                        if member_resp.ok:
                            candidate = member_resp.json()
                            if isinstance(candidate, dict):
                                bot_member = candidate
                    except Exception:
                        bot_member = None
        except Exception as exc:
            logger.warning("Lỗi fetch live structure guild %s: %s", gid, exc)
            return None

        roles = []
        for raw in raw_roles:
            if not isinstance(raw, dict):
                continue
            role_id = str(raw.get("id") or "")
            is_everyone = role_id == gid or raw.get("name") == "@everyone"
            roles.append({
                "id": role_id,
                "name": str(raw.get("name") or ""),
                "color": _discord_int(raw.get("color"), 0),
                "position": _discord_int(raw.get("position"), 0),
                "permissions": str(raw.get("permissions") or "0"),
                "hoist": bool(raw.get("hoist", False)),
                "managed": bool(raw.get("managed", False)),
                "mentionable": bool(raw.get("mentionable", False)),
                "is_everyone": is_everyone,
            })
        roles.sort(key=lambda role: role["position"], reverse=True)

        everyone_bits = 0
        role_bits: dict[str, int] = {}
        role_positions: dict[str, int] = {}
        for role in roles:
            bits = _discord_int(role.get("permissions"), 0)
            role_bits[role["id"]] = bits
            role_positions[role["id"]] = _discord_int(role.get("position"), 0)
            if role.get("is_everyone"):
                everyone_bits |= bits

        member_role_ids = [str(role_id) for role_id in ((bot_member or {}).get("roles") or [])]
        permission_bits = everyone_bits if bot_member is not None else 0
        for role_id in member_role_ids:
            permission_bits |= role_bits.get(role_id, 0)
        if bot_user_id and guild_owner_id and bot_user_id == guild_owner_id:
            permission_bits |= ADMINISTRATOR
        administrator = bool(permission_bits & ADMINISTRATOR)
        bot_top_role_pos = max((role_positions.get(role_id, 0) for role_id in member_role_ids), default=0)
        bot_permissions = {
            "bitfield": str(permission_bits),
            "administrator": administrator,
            "manage_channels": administrator or bool(permission_bits & MANAGE_CHANNELS),
            "manage_roles": administrator or bool(permission_bits & MANAGE_ROLES),
        }

        bitrate_by_tier = {0: 96000, 1: 128000, 2: 256000, 3: 384000}
        result = {
            "channels": copy.deepcopy(channels),
            "roles": roles,
            "owner_id": guild_owner_id,
            "bot_in_guild": bot_member is not None,
            "bot_top_role_pos": bot_top_role_pos,
            "bot_permissions": bot_permissions,
            "guild_features": guild_features,
            "bitrate_limit": bitrate_by_tier.get(premium_tier, 96000),
        }

        with _server_builder_tree_lock:
            now = time.time()
            cutoff = now - _SERVER_BUILDER_TREE_TTL
            for stale_gid in [key for key, value in _server_builder_tree_cache.items() if value[0] < cutoff]:
                _server_builder_tree_cache.pop(stale_gid, None)
            if len(_server_builder_tree_cache) >= _SERVER_BUILDER_TREE_CACHE_MAX:
                oldest = min(_server_builder_tree_cache, key=lambda key: _server_builder_tree_cache[key][0])
                _server_builder_tree_cache.pop(oldest, None)
            _server_builder_tree_cache[gid] = (now, copy.deepcopy(result))
        return copy.deepcopy(result)


def get_actor_guild_authority(
    guild_id: str,
    user_id: str,
    snapshot: dict | None,
    *,
    bypass_member_cache: bool = False,
) -> dict | None:
    """Resolve the acting user's live Discord permission ceiling and top role position."""
    if snapshot is None:
        return None

    uid = str(user_id or "").strip()
    owner_id = str(snapshot.get("owner_id") or "").strip()
    is_owner = bool(uid and owner_id and uid == owner_id)
    if is_owner:
        return {
            "is_owner": True,
            "user_top_role_pos": None,
            "administrator": True,
            "manage_guild": True,
            "manage_channels": True,
            "manage_roles": True,
            "bitfield": str(ALL_KNOWN_PERMISSIONS_MASK),
            "granted": list(PERMISSION_BITS.values()),
            "member_role_ids": [],
        }

    if not snapshot.get("bot_in_guild"):
        if bypass_member_cache:
            return None
        return {
            "is_owner": False,
            "user_top_role_pos": 0,
            "administrator": False,
            "manage_guild": False,
            "manage_channels": False,
            "manage_roles": False,
            "bitfield": "0",
            "granted": [],
            "member_role_ids": [],
        }

    member_role_ids = get_member_roles_strict(guild_id, uid, bypass_cache=bypass_member_cache)
    if member_role_ids is None:
        if bypass_member_cache:
            return None
        member_role_ids = []

    gid = str(guild_id or "").strip()
    everyone_bits = 0
    role_bits: dict[str, int] = {}
    role_positions: dict[str, int] = {}
    for role in snapshot.get("roles") or []:
        if not isinstance(role, dict):
            continue
        rid = str(role.get("id") or "").strip()
        raw_perms = role.get("permissions", role.get("permission_bits", 0))
        if isinstance(raw_perms, list):
            bits = permissions_to_bitfield(raw_perms)
        else:
            bits = _discord_int(raw_perms, 0)
        pos = _discord_int(role.get("position"), 0)
        is_ev = (
            bool(role.get("is_everyone"))
            or rid == "@everyone"
            or (bool(gid) and rid == gid)
            or role.get("name") == "@everyone"
        )
        if is_ev:
            everyone_bits |= bits
        if rid:
            role_bits[rid] = bits
            role_positions[rid] = pos

    clean_member_role_ids = [str(r) for r in member_role_ids if r is not None and str(r).strip()]
    actor_bits = everyone_bits
    for rid in clean_member_role_ids:
        actor_bits |= role_bits.get(rid, 0)
    user_top_role_pos = max((role_positions.get(rid, 0) for rid in clean_member_role_ids), default=0)
    actor_admin = bool(actor_bits & ADMINISTRATOR)
    effective_bits = ALL_KNOWN_PERMISSIONS_MASK if actor_admin else actor_bits
    return {
        "is_owner": False,
        "user_top_role_pos": user_top_role_pos,
        "administrator": actor_admin,
        "manage_guild": actor_admin or bool(actor_bits & MANAGE_GUILD),
        "manage_channels": actor_admin or bool(actor_bits & MANAGE_CHANNELS),
        "manage_roles": actor_admin or bool(actor_bits & MANAGE_ROLES),
        "bitfield": str(effective_bits),
        "granted": normalize_role_permissions(effective_bits),
        "member_role_ids": clean_member_role_ids,
    }


def invalidate_server_builder_tree_cache(guild_id: str) -> None:
    """Invalidate the short-lived Server Builder Discord snapshot."""
    with _server_builder_tree_lock:
        _server_builder_tree_cache.pop(str(guild_id), None)


# ─── SSRF guard cho URL người dùng nhập (P1.8) ─────────────────────────────────

_BLOCKED_HOSTNAMES = {
    "localhost", "localhost.localdomain", "metadata.google.internal",
    "host.docker.internal", "metadata", "instance-data"
}

_DNS_CACHE: dict[str, tuple[float, bool]] = {}
_DNS_CACHE_TTL = 60.0  # cache kết quả DNS 60s để giảm tải cho Termux


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _cache_dns_result(host: str, is_safe: bool) -> None:
    if len(_DNS_CACHE) > 500:
        _DNS_CACHE.clear()
    _DNS_CACHE[host] = (time.time(), is_safe)


def is_safe_http_url(url: str) -> bool:
    """
    Chỉ cho phép URL http(s) trỏ ra Internet công cộng.
    Chặn:
    - Scheme không phải http hoặc https.
    - Hostname rỗng, bị cấm (.local, .internal, .lan, localhost...).
    - IP dạng số (decimal, octal) và IPv6 loopback.
    - Phân giải DNS kiểm tra toàn bộ IP (IPv4 & IPv6): chặn dải private,
      loopback, link-local (169.254.x), reserved, multicast.
    - Có cơ chế cache kết quả DNS 60s để tiết kiệm tài nguyên mạng cho Termux.
    """
    if not url or not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False

    host = (parsed.hostname or "").strip().lower()
    if not host or host in _BLOCKED_HOSTNAMES or host.endswith((".local", ".internal", ".lan")):
        return False

    # Kiểm tra cache DNS
    now = time.time()
    cached = _DNS_CACHE.get(host)
    if cached and (now - cached[0]) < _DNS_CACHE_TTL:
        return cached[1]

    # 1. Kiểm tra nếu host là IP literal (kể cả dạng số nguyên decimal)
    try:
        if host.isdigit():
            ip_obj = ipaddress.ip_address(int(host))
            if _is_disallowed_ip(ip_obj):
                _cache_dns_result(host, False)
                return False
        else:
            ip_obj = ipaddress.ip_address(host)
            if _is_disallowed_ip(ip_obj):
                _cache_dns_result(host, False)
                return False
    except ValueError:
        pass  # Hostname thông thường dạng tên miền

    # 2. Phân giải DNS thực tế để kiểm tra IP đích
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_info = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        if not addr_info:
            _cache_dns_result(host, False)
            return False

        for item in addr_info:
            sockaddr = item[4]
            ip_str = sockaddr[0]
            try:
                ip_obj = ipaddress.ip_address(ip_str)
                if _is_disallowed_ip(ip_obj):
                    _cache_dns_result(host, False)
                    return False
            except ValueError:
                _cache_dns_result(host, False)
                return False
    except (socket.gaierror, socket.herror, TimeoutError):
        _cache_dns_result(host, False)
        return False
    except Exception:
        _cache_dns_result(host, False)
        return False

    _cache_dns_result(host, True)
    return True


def safe_download_image(url: str, max_bytes: int = 5 * 1024 * 1024, timeout: float = 8.0) -> bytes | None:
    """Fetch only through the pinned, bounded, proxy-free public transport."""
    from secure_http_transport import fetch_public_bytes
    result = fetch_public_bytes(url, max_bytes=max_bytes, timeout=timeout)
    return result[0] if result else None


async def async_safe_download_image(url: str, max_bytes: int = 5 * 1024 * 1024, timeout: float = 8.0) -> bytes | None:
    """Use the same DNS/socket policy off the bot event loop."""
    from secure_http_transport import async_fetch_public_bytes
    result = await async_fetch_public_bytes(url, max_bytes=max_bytes, timeout=timeout)
    return result[0] if result else None
