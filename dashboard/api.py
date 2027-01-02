"""
api.py — REST JSON API endpoints for the dashboard.
Imported as a Blueprint and registered in app.py.
"""
import sys, os, time, json, threading
_V2_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _V2_DIR)
sys.path.insert(0, os.path.join(_V2_DIR, "bot"))  # cho card_generator, checks, etc.

from flask import Blueprint, Response, request, jsonify, session
import requests
import logging
import database as db
import config
from i18n import i18n as i18n_manager
from dashboard import auth as _auth
from dashboard.extensions import limiter

logger = logging.getLogger("ZerynBot.DashboardAPI")

api = Blueprint("api", __name__, url_prefix="/api")

# ─── O4: mot lan goi Discord cho ca dam request, khong phai tung endpoint ──────
# Dashboard poll nhieu API cung luc (4 thread Waitress). Khi TTL danh sach guild trong
# session het han, CA BON thread cung thay "cu" va cung goi /users/@me/guilds +
# /users/@me/guilds/<id>/bot — gap 4 lan round-trip Discord cho MOT lan refresh, va
# Discord gioi han rate-limit theo token nen no thang thanh 429.
_GUILD_REFRESH_MEMO_TTL = 10.0
_guild_refresh_lock = threading.Lock()
_guild_refresh_memo: dict = {}   # oauth_token_id -> (ts, guilds) — KHONG bao gio giu token


def _refresh_guilds_once(token_id: str, access_token: str):
    """Trả về danh sách guild mới, bản đang có, hoặc None (để caller dùng tiếp list cũ).

    Thread kh lay duoc lock se KHONG cho — no dung ket qua cua thread dang refresh hoac
    danh sach cu trong session. Duoc danh doi: permission co the cu them toi
    _GUILD_REFRESH_MEMO_TTL giay, thay vi 4 request cung cho Discord.
    """
    now = time.time()
    hit = _guild_refresh_memo.get(token_id)
    if hit and now - hit[0] < _GUILD_REFRESH_MEMO_TTL:
        return hit[1]
    if not _guild_refresh_lock.acquire(blocking=False):
        return hit[1] if hit else None
    try:
        hit = _guild_refresh_memo.get(token_id)
        if hit and time.time() - hit[0] < _GUILD_REFRESH_MEMO_TTL:
            return hit[1]
        guilds = _auth.get_manageable_guilds(access_token)
        _guild_refresh_memo[token_id] = (time.time(), guilds)
        if len(_guild_refresh_memo) > 200:
            cutoff = time.time() - _GUILD_REFRESH_MEMO_TTL
            for stale in [k for k, v in _guild_refresh_memo.items() if v[0] < cutoff]:
                _guild_refresh_memo.pop(stale, None)
        return guilds
    finally:
        _guild_refresh_lock.release()


def _require_guild_access(guild_id: str):
    """Xác thực quyền truy cập guild cho API.
    Kiểm tra:
    1. Đã đăng nhập Discord (session có user và access_token).
    2. Tự động làm mới danh sách guild theo TTL (SESSION_GUILD_TTL).
    3. User có quyền quản lý guild (MANAGE_GUILD / Administrator) và bot có trong guild.
    4. Kiểm tra bot_admin_roles nếu server có cấu hình.
    """
    if "user" not in session or not session.get("user"):
        return jsonify({"error": "Unauthorized"}), 401

    token = _auth.get_access_token()
    if not token:
        return jsonify({"error": "Unauthorized"}), 401

    now = time.time()
    fetched_at = session.get("guilds_fetched_at", 0) or 0
    if now - fetched_at >= _auth.SESSION_GUILD_TTL:
        try:
            guilds = _refresh_guilds_once(str(session.get("oauth_token_id") or ""), token)
            if guilds is not None:
                session["guilds"] = guilds
                session["guilds_fetched_at"] = now
            # None = dang co thread khac refresh: giu list cu, KHONG cap nhat
            # guilds_fetched_at de request sau thu lai.
        except requests.HTTPError as e:
            if getattr(e.response, "status_code", None) == 401:
                session.clear()
                return jsonify({"error": "Session expired, please login again"}), 401
        except Exception:
            pass

    guilds = session.get("guilds", [])
    guild_info = next((g for g in guilds if str(g.get("id")) == str(guild_id)), None)
    if not guild_info or not guild_info.get("bot_in_guild"):
        return jsonify({"error": "Forbidden: No access to this server"}), 403

    # Kiểm tra bot_admin_roles (nếu có cấu hình và user không phải Owner)
    settings = db.get_guild_settings(guild_id)
    admin_roles_str = settings.get("bot_admin_roles", "[]")
    if admin_roles_str and not guild_info.get("owner"):
        try:
            admin_roles = json.loads(admin_roles_str)
        except Exception:
            admin_roles = []
        if admin_roles:
            user_id = str(session["user"]["id"])
            member_roles = _auth.get_member_roles(guild_id, user_id)
            if not any(r in admin_roles for r in member_roles):
                return jsonify({"error": "Forbidden: Missing bot admin role"}), 403

    return None


def _require_channel_in_guild(guild_id: str, channel_id):
    """P0.4: chặn gửi tin/embed sang kênh KHÔNG thuộc guild (IDOR cross-server).
    Trả về None nếu hợp lệ, ngược lại trả về response lỗi."""
    if not channel_id:
        return jsonify({"error": "Vui lòng chọn kênh"}), 400
    if not _auth.channel_belongs_to_guild(guild_id, channel_id):
        return jsonify({"error": "⛔ Kênh không thuộc server này hoặc không xác thực được."}), 403
    return None


def _discord_response_ok(resp) -> bool:
    """True khi phản hồi Discord thành công (2xx). Chịu được mock không có .ok."""
    status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        return 200 <= status < 300
    try:
        return bool(resp.ok)
    except Exception:
        return False


def _delete_discord_message(base_url: str, message_id: str) -> bool:
    """Xoá tin Discord best-effort; không bao giờ ném lỗi ra ngoài."""
    try:
        resp = requests.delete(
            f"{base_url}/{message_id}",
            headers={"Authorization": f"Bot {config.TOKEN}"},
            timeout=5,
        )
        return _discord_response_ok(resp)
    except Exception as exc:
        logger.warning("[API] Discord message cleanup failed: %s", exc)
        return False


# ─── Welcome / Goodbye settings ────────────────────────────────────────────────

@api.route("/guild/<guild_id>/welcome", methods=["POST"])
def save_welcome(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    data = request.json or {}

    # P0.4: Chống IDOR cài cắm kênh của server khác
    welcome_cid = data.get("welcome_channel_id")
    if welcome_cid and str(welcome_cid).strip():
        err = _require_channel_in_guild(guild_id, str(welcome_cid).strip())
        if err:
            return err
    goodbye_cid = data.get("goodbye_channel_id")
    if goodbye_cid and str(goodbye_cid).strip():
        err = _require_channel_in_guild(guild_id, str(goodbye_cid).strip())
        if err:
            return err

    allowed_fields = {
        "welcome_channel_id", "welcome_message", "welcome_use_embed",
        "welcome_embed_color", "welcome_embed_title",
        "goodbye_channel_id", "goodbye_message", "goodbye_use_embed",
        "goodbye_embed_color", "goodbye_embed_title",
    }
    fields = {k: v for k, v in data.items() if k in allowed_fields}
    if fields:
        db.upsert_guild(guild_id, **fields)
    return jsonify({"ok": True})


# ─── Modules ───────────────────────────────────────────────────────────────────

@api.route("/guild/<guild_id>/modules", methods=["GET"])
def get_modules(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    return jsonify(db.get_guild_modules(guild_id))


@api.route("/guild/<guild_id>/modules/<module_name>", methods=["POST"])
def toggle_module(guild_id: str, module_name: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    data = request.json or {}
    raw_enabled = data.get("enabled", True)
    if isinstance(raw_enabled, str):
        # bool("false") == True: chuỗi "false"/"0" từ form cũ phải hiểu là tắt.
        enabled = raw_enabled.strip().lower() in {"1", "true", "yes", "on"}
    else:
        enabled = bool(raw_enabled)
    if not db.set_module(guild_id, module_name, enabled):
        return jsonify({"ok": False, "error": "unknown_module"}), 400
    return jsonify({"ok": True, "enabled": enabled})


# ─── Saved embeds ──────────────────────────────────────────────────────────────

@api.route("/guild/<guild_id>/embeds", methods=["GET"])
def list_embeds(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    embeds = db.get_saved_embeds(guild_id)
    return jsonify(embeds)


def _clean_saved_embed(embed_data: dict) -> dict:
    """Chuẩn hoá payload embed đã lưu (dùng chung cho tạo mới và cập nhật)."""
    clean_embed = {
        "title": str(embed_data.get("title", ""))[:256],
        "description": str(embed_data.get("description", ""))[:4096],
        "color": str(embed_data.get("color", "#5865f2"))[:10],
    }
    url = embed_data.get("url")
    if url and isinstance(url, str) and url.strip().startswith(("http://", "https://")):
        clean_embed["url"] = url.strip()[:1024]

    author = embed_data.get("author")
    if isinstance(author, dict):
        clean_embed["author"] = {"name": str(author.get("name", ""))[:256]}

    footer = embed_data.get("footer")
    if isinstance(footer, dict):
        clean_embed["footer"] = {"text": str(footer.get("text", ""))[:2048]}
        f_icon = footer.get("icon_url")
        if f_icon and isinstance(f_icon, str) and f_icon.strip().startswith(("http://", "https://")):
            clean_embed["footer"]["icon_url"] = f_icon.strip()[:1024]

    for img_key in ("thumbnail", "image"):
        img_val = embed_data.get(img_key)
        if img_val and isinstance(img_val, str) and img_val.strip().startswith(("http://", "https://")):
            clean_embed[img_key] = img_val.strip()[:1024]

    raw_fields = embed_data.get("fields", [])
    if isinstance(raw_fields, list):
        clean_fields = []
        for f in raw_fields[:25]:
            if isinstance(f, dict):
                f_name = str(f.get("name", "")).strip()[:256]
                f_val = str(f.get("value", "")).strip()[:1024]
                if f_name or f_val:
                    clean_fields.append({
                        "name": f_name or "—",
                        "value": f_val or "—",
                        "inline": bool(f.get("inline", False))
                    })
        clean_embed["fields"] = clean_fields
    return clean_embed


def _update_saved_embed(guild_id: str, embed_id: int, name: str, clean_embed: dict) -> bool:
    """Cập nhật đúng một bản ghi embed trong phạm vi guild (không tạo bản mới)."""
    with db._connect_sync() as conn:
        cur = conn.execute(
            "UPDATE saved_embeds SET name = ?, embed_json = ? WHERE id = ? AND guild_id = ?",
            (name, json.dumps(clean_embed, ensure_ascii=False), int(embed_id), str(guild_id)),
        )
        conn.commit()
        return cur.rowcount == 1


@api.route("/guild/<guild_id>/embeds", methods=["POST"])
def create_embed(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    data = request.json or {}
    name = str(data.get("name", "Embed không tên")).strip()[:100]
    embed_data = data.get("embed", {})
    if not isinstance(embed_data, dict):
        return jsonify({"error": "Dữ liệu embed không hợp lệ"}), 400

    clean_embed = _clean_saved_embed(embed_data)

    raw_embed_id = data.get("id") or data.get("embed_id")
    if raw_embed_id is not None:
        try:
            embed_id = int(raw_embed_id)
        except (TypeError, ValueError):
            return jsonify({"error": "ID embed không hợp lệ"}), 400
        if embed_id <= 0:
            return jsonify({"error": "ID embed không hợp lệ"}), 400
        if not _update_saved_embed(guild_id, embed_id, name, clean_embed):
            return jsonify({"error": "Không tìm thấy embed"}), 404
        return jsonify({"ok": True, "id": embed_id, "updated": True})

    embed_id = db.save_embed(guild_id, name, clean_embed)
    return jsonify({"ok": True, "id": embed_id})


@api.route("/guild/<guild_id>/embeds/<int:embed_id>", methods=["DELETE"])
def delete_embed(guild_id: str, embed_id: int):
    err = _require_guild_access(guild_id)
    if err:
        return err
    db.delete_embed(embed_id, guild_id)
    return jsonify({"ok": True})


# ─── Channels (for dropdowns) ──────────────────────────────────────────────────

@api.route("/guild/<guild_id>/channels", methods=["GET"])
def get_channels(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    return jsonify(db.get_guild_channels(guild_id))


# ─── Send embed / message to a channel ────────────────────────────────────────

@api.route("/guild/<guild_id>/send-embed", methods=["POST"])
@limiter.limit("20/minute")
def send_embed_to_channel(guild_id: str):
    """Send an embed (and/or plain text) to a Discord channel using the bot token."""
    err = _require_guild_access(guild_id)
    if err:
        return err

    data       = request.json or {}
    channel_id = data.get("channel_id")
    embed_data  = data.get("embed") or {}
    content     = data.get("content", "")

    ch_err = _require_channel_in_guild(guild_id, channel_id)
    if ch_err:
        return ch_err

    discord_embed = _build_discord_embed(embed_data)

    payload: dict = {}
    if content:
        payload["content"] = str(content)[:2000]
    if discord_embed:
        payload["embeds"] = [discord_embed]

    if not payload:
        return jsonify({"error": "Không có nội dung để gửi (embed trống)"}), 400

    try:
        resp = requests.post(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            headers={"Authorization": f"Bot {config.TOKEN}",
                     "Content-Type": "application/json"},
            json=payload,
            timeout=10,
        )
        if resp.status_code in (200, 201):
            return jsonify({"ok": True})
        try:
            err_msg = resp.json().get("message", resp.text)
        except Exception:
            err_msg = resp.text
        return jsonify({"error": err_msg}), resp.status_code
    except Exception as exc:
        logger.warning("[API] send panel error: %s", exc)
        return jsonify({"error": "internal_error"}), 500


def _build_discord_embed(data: dict) -> dict:
    """Convert dashboard embed dict → Discord API embed object."""
    if not data:
        return {}
    e: dict = {}

    if data.get("color"):
        try:
            e["color"] = int(str(data["color"]).lstrip("#"), 16)
        except Exception:
            e["color"] = 0x5865F2

    if data.get("title"):
        e["title"] = str(data["title"])[:256]
    if data.get("url"):
        e["url"] = str(data["url"])
    if data.get("description"):
        e["description"] = str(data["description"])[:4096]

    author = data.get("author") or {}
    if isinstance(author, dict) and author.get("name"):
        e["author"] = {"name": str(author["name"])[:256]}

    if data.get("thumbnail"):
        e["thumbnail"] = {"url": str(data["thumbnail"])}
    if data.get("image"):
        e["image"] = {"url": str(data["image"])}

    footer = data.get("footer") or {}
    if isinstance(footer, dict) and footer.get("text"):
        fo = {"text": str(footer["text"])[:2048]}
        if footer.get("icon_url"):
            fo["icon_url"] = str(footer["icon_url"])
        e["footer"] = fo

    raw_fields = data.get("fields") or []
    if raw_fields:
        e["fields"] = [
            {
                "name":   str(f.get("name",  "\u200b"))[:256],
                "value":  str(f.get("value", "\u200b"))[:1024],
                "inline": bool(f.get("inline", False)),
            }
            for f in raw_fields[:25]
            if f.get("name") or f.get("value")
        ]

    return e


# ─── Ticket Panels ────────────────────────────────────────────────────────────

@api.route("/guild/<guild_id>/tickets", methods=["POST"])
@limiter.limit("10/minute")
def save_ticket(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    data = request.json or {}
    panel_data = data.get("panel", {})
    buttons_data = data.get("buttons", [])
    
    panel_id = db.save_ticket_panel(guild_id, panel_data, buttons_data)
    if not panel_id:
        return jsonify({"error": "Không tìm thấy panel"}), 404
    return jsonify({"ok": True, "id": panel_id})


@api.route("/guild/<guild_id>/tickets/<int:panel_id>", methods=["DELETE"])
def delete_ticket(guild_id: str, panel_id: int):
    err = _require_guild_access(guild_id)
    if err:
        return err
    
    if not db.delete_ticket_panel(panel_id, guild_id):
        return jsonify({"error": "Không tìm thấy panel"}), 404
    return jsonify({"ok": True})


@api.route("/guild/<guild_id>/tickets/<int:panel_id>/send", methods=["POST"])
@limiter.limit("10/minute")
def send_ticket_panel(guild_id: str, panel_id: int):
    err = _require_guild_access(guild_id)
    if err:
        return err
        
    panel = db.get_ticket_panel(panel_id, guild_id)
    if not panel:
        return jsonify({"error": "Không tìm thấy panel"}), 404

    ch_err = _require_channel_in_guild(guild_id, panel.get("channel_id"))
    if ch_err:
        return ch_err

    # Build embed
    embed_data = {
        "title": panel.get("title"),
        "description": panel.get("description"),
        "color": panel.get("color"),
        "image": panel.get("image_url"),
        "thumbnail": panel.get("thumbnail_url"),
        "footer": {"text": panel.get("footer_text")} if panel.get("footer_text") else None
    }
    discord_embed = _build_discord_embed(embed_data)
    
    # Build buttons components
    STYLE_MAP = {
        "primary": 1,
        "secondary": 2,
        "success": 3,
        "danger": 4
    }
    buttons = panel.get("buttons", [])
    discord_components = []
    if buttons:
        action_row = {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": STYLE_MAP.get(btn["style"], 1),
                    "label": btn["label"],
                    "custom_id": f"ticket:btn:{btn['id']}"
                }
                for btn in buttons[:5] # Max 5 buttons per action row in Discord
            ]
        }
        discord_components.append(action_row)
        
    payload = {
        "embeds": [discord_embed] if discord_embed else []
    }
    if discord_components:
        payload["components"] = discord_components
        
    if not payload["embeds"] and not payload.get("components"):
        return jsonify({"error": "Nội dung panel trống!"}), 400
        
    # Prefer editing the existing message in place (same channel). Never delete
    # the old panel before a replacement exists and is persisted.
    old_msg_id = panel.get("message_id")
    base_url = f"https://discord.com/api/v10/channels/{panel['channel_id']}/messages"
    headers_json = {"Authorization": f"Bot {config.TOKEN}", "Content-Type": "application/json"}
    if old_msg_id:
        try:
            edit_resp = requests.patch(
                f"{base_url}/{old_msg_id}",
                headers=headers_json,
                json=payload,
                timeout=10,
            )
            if _discord_response_ok(edit_resp):
                return jsonify({"ok": True, "message_id": old_msg_id, "edited": True})
        except Exception as exc:
            logger.warning("[API] ticket in-place edit failed: %s", exc)

    # Send the replacement first; only bind it when the panel snapshot is still
    # current, then clean up the old message as a separate best-effort step.
    try:
        resp = requests.post(
            base_url,
            headers=headers_json,
            json=payload,
            timeout=10,
        )
        if resp.status_code in (200, 201):
            try:
                new_msg_id = str(resp.json().get("id") or "")
            except Exception:
                new_msg_id = ""
            if not new_msg_id:
                return jsonify({"error": "Discord không trả về ID tin nhắn"}), 502

            current = db.get_ticket_panel(panel_id, guild_id)
            if current != panel:
                _delete_discord_message(base_url, new_msg_id)
                return jsonify({
                    "error": "Panel vừa được thay đổi. Tải lại trang rồi gửi lại panel.",
                    "code": "ticket_panel_conflict",
                }), 409

            try:
                bound = db.update_panel_message_id(panel_id, guild_id, new_msg_id)
                confirmed = db.get_ticket_panel(panel_id, guild_id) if bound else None
                if not bound or not confirmed or str(confirmed.get("message_id")) != new_msg_id:
                    raise RuntimeError("Scoped ticket message binding was not confirmed")
            except Exception:
                _delete_discord_message(base_url, new_msg_id)
                logger.warning("[API] ticket new-message binding failed")
                return jsonify({"error": "Không lưu được ID tin nhắn panel"}), 500

            cleanup_ok = True
            if old_msg_id and str(old_msg_id) != new_msg_id:
                try:
                    del_resp = requests.delete(
                        f"{base_url}/{old_msg_id}",
                        headers={"Authorization": f"Bot {config.TOKEN}"},
                        timeout=5,
                    )
                    if not _discord_response_ok(del_resp):
                        cleanup_ok = False
                except Exception:
                    cleanup_ok = False
                if not cleanup_ok:
                    logger.warning("[API] ticket old-message cleanup failed")

            result = {"ok": True, "message_id": new_msg_id, "replaced": bool(old_msg_id)}
            if not cleanup_ok:
                result["cleanup_error"] = "old_message_not_deleted"
            return jsonify(result)

        try:
            err_msg = resp.json().get("message", resp.text)
        except Exception:
            err_msg = resp.text
        return jsonify({"error": f"Discord API Error: {err_msg}"}), resp.status_code
    except Exception as exc:
        logger.warning("[API] send panel error: %s", exc)
        return jsonify({"error": "internal_error"}), 500


# ─── Reaction Roles ───────────────────────────────────────────────────────────

@api.route("/guild/<guild_id>/reactionroles", methods=["POST"])
@limiter.limit("10/minute")
def save_reaction_role(guild_id: str):
    err = _require_guild_access(guild_id)
    if err:
        return err
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("panel", {}), dict):
        return jsonify({"error": i18n_manager.translate(session.get("ui_lang", "vi"), "common.error")}), 400
    panel_data = data.get("panel", {})
    items_data = data.get("items", [])
    # Scope must be checked before content validation to avoid cross-guild probes.
    if panel_data.get("id") and not db.get_reaction_roles_panel(panel_data["id"], guild_id):
        return jsonify({"error": "Không tìm thấy panel"}), 404
    from reaction_role_components import validate_reaction_role_panel
    if not isinstance(panel_data.get("name"), str) or not panel_data["name"].strip():
        return jsonify({"error": i18n_manager.translate(session.get("ui_lang", "vi"), "reactionroles.alert_name_required")}), 400
    try:
        validate_reaction_role_panel(dict(panel_data, items=items_data))
    except (ValueError, TypeError) as exc:
        key = str(exc) if isinstance(exc, ValueError) else "common.error"
        return jsonify({"error": i18n_manager.translate(session.get("ui_lang", "vi"), key)}), 400
    ch_err = _require_channel_in_guild(guild_id, panel_data.get("channel_id"))
    if ch_err:
        return ch_err
    from dashboard.web_helpers import _assignment_roles
    _assignment_roles(guild_id, [item["role_id"] for item in items_data])
    panel_data = dict(panel_data, mode=panel_data.get("mode", "reaction"))
    items_data = [dict(item, emoji=item.get("emoji", ""), label=item.get("label", ""),
                       style=item.get("style", "secondary")) for item in items_data]
    panel_id = db.save_reaction_roles_panel(guild_id, panel_data, items_data)
    if not panel_id:
        return jsonify({"error": "Không tìm thấy panel"}), 404
    return jsonify({"ok": True, "id": panel_id})


@api.route("/guild/<guild_id>/reactionroles/<int:panel_id>", methods=["DELETE"])
def delete_reaction_role(guild_id: str, panel_id: int):
    err = _require_guild_access(guild_id)
    if err:
        return err
    
    if not db.delete_reaction_roles_panel(panel_id, guild_id):
        return jsonify({"error": "Không tìm thấy panel"}), 404
    return jsonify({"ok": True})


@api.route("/guild/<guild_id>/reactionroles/<int:panel_id>/send", methods=["POST"])
@limiter.limit("10/minute")
def send_reaction_role_panel(guild_id: str, panel_id: int):
    err = _require_guild_access(guild_id)
    if err:
        return err
        
    panel = db.get_reaction_roles_panel(panel_id, guild_id)
    if not panel:
        return jsonify({"error": "Không tìm thấy panel"}), 404

    ch_err = _require_channel_in_guild(guild_id, panel.get("channel_id"))
    if ch_err:
        return ch_err

    embed_data = {
        "title": panel.get("title"),
        "description": panel.get("description"),
        "color": panel.get("color"),
        "image": panel.get("image_url"),
        "thumbnail": panel.get("thumbnail_url"),
        "footer": {"text": panel.get("footer_text")} if panel.get("footer_text") else None
    }
    discord_embed = _build_discord_embed(embed_data)
    
    from reaction_role_components import build_reaction_role_components
    payload = {
        "embeds": [discord_embed] if discord_embed else [],
        "allowed_mentions": {"parse": []},
    }
    try:
        components = build_reaction_role_components(panel)
    except ValueError as exc:
        return jsonify({"error": i18n_manager.translate(session.get("ui_lang", "vi"), str(exc))}), 400
    from dashboard.web_helpers import _assignment_roles
    _assignment_roles(guild_id, [item["role_id"] for item in panel.get("items", [])])
    if components:
        payload["components"] = components
    if not payload["embeds"] and not components:
        return jsonify({"error": "Nội dung panel trống!"}), 400

    import urllib.parse
    old_msg_id = panel.get("message_id")
    try:
        resp = requests.post(
            f"https://discord.com/api/v10/channels/{panel['channel_id']}/messages",
            headers={"Authorization": f"Bot {config.TOKEN}",
                     "Content-Type": "application/json"},
            json=payload,
            timeout=10,
        )
        if resp.status_code in (200, 201):
            from reaction_role_components import numeric_id
            new_msg_id = numeric_id(resp.json().get("id"))
            base_url = f"https://discord.com/api/v10/channels/{panel['channel_id']}/messages"
            ui_lang = session.get("ui_lang", "vi")

            # Legacy reaction panels must attach every emoji to the NEW message
            # before it replaces the live old panel. Any rejected PUT keeps the
            # old binding untouched and removes the incomplete new message.
            items = panel.get("items", []) if panel.get("mode", "reaction") == "reaction" else []
            failed_emoji = None
            failed_emojis = []
            failure_status = None
            for index, item in enumerate(items):
                emoji = item["emoji"]
                # For custom emojis like <:name:id>, the API expects name:id
                if emoji.startswith("<:") and emoji.endswith(">"):
                    emoji_parsed = emoji.strip("<>").split(":", 1)[1]  # yields name:id
                elif emoji.startswith("<a:") and emoji.endswith(">"):
                    emoji_parsed = emoji.strip("<>").split(":", 1)[1]
                else:
                    emoji_parsed = emoji
                emoji_encoded = urllib.parse.quote(emoji_parsed)
                try:
                    reaction_resp = requests.put(
                        f"{base_url}/{new_msg_id}/reactions/{emoji_encoded}/@me",
                        headers={"Authorization": f"Bot {config.TOKEN}"},
                        timeout=5,
                    )
                    reaction_ok = _discord_response_ok(reaction_resp)
                    status = getattr(reaction_resp, "status_code", None)
                    if not reaction_ok and isinstance(status, int):
                        failure_status = status
                except Exception as exc:
                    logger.warning("[API] add reaction failed for %r: %s", emoji, exc)
                    reaction_ok = False
                if not reaction_ok:
                    failed_emoji = emoji
                    failed_emojis = [str(it.get("emoji", "")) for it in items[index:]]
                    break

            if failed_emoji is not None:
                _delete_discord_message(base_url, new_msg_id)
                status = failure_status if isinstance(failure_status, int) and failure_status >= 400 else 502
                return jsonify({
                    "error": i18n_manager.translate(ui_lang, "reactionroles.reaction_add_failed"),
                    "code": "reaction_add_failed",
                    "emoji": failed_emoji,
                    "failed_emojis": failed_emojis,
                }), status

            binding_conflict = False
            try:
                bound = db.update_reaction_roles_message_id(
                    panel_id, guild_id, new_msg_id, expected_panel=panel)
                binding_conflict = not bound
                confirmed = db.get_reaction_roles_panel(panel_id, guild_id) if bound else None
                if not confirmed or str(confirmed.get("message_id")) != new_msg_id:
                    raise RuntimeError("Scoped message binding was not confirmed")
            except Exception:
                # Never remove the working old panel if persistence failed.
                if not _delete_discord_message(base_url, new_msg_id):
                    logger.warning("[API] reaction-role new-message compensation failed")
                if binding_conflict:
                    return jsonify({"error": i18n_manager.translate(ui_lang, "reactionroles.panel_conflict"),
                                    "code": "reaction_role_panel_conflict"}), 409
                raise

            cleanup_ok = True
            if old_msg_id and str(old_msg_id) != new_msg_id:
                cleanup_ok = _delete_discord_message(base_url, old_msg_id)
                if not cleanup_ok:
                    logger.warning("[API] reaction-role old-message cleanup failed")

            result = {"ok": True, "message_id": new_msg_id}
            if not cleanup_ok:
                result["cleanup_error"] = "old_message_not_deleted"
            return jsonify(result)
            
        try:
            err_msg = resp.json().get("message", resp.text)
        except Exception:
            err_msg = resp.text
        return jsonify({"error": f"Discord API Error: {err_msg}"}), resp.status_code
    except Exception as exc:
        logger.warning("[API] send panel error: %s", exc)
        return jsonify({"error": "internal_error"}), 500


# ─── Test welcome/goodbye banner card ─────────────────────────────────────────

def _build_test_card(card_type: str, guild_id: str, bg_url):
    """Tạo PNG thẻ welcome/goodbye y hệt lúc bot gửi — dùng CHUNG cho
    send-test-card và welcome-card-preview (preview = ảnh thật, đồng bộ 100%).

    Trả về (buf, None) khi thành công hoặc (None, (thông_báo_lỗi, http_status)).
    """
    from flask import session as flask_session

    user         = flask_session.get("user", {})
    avatar_url   = flask_session.get("avatar", "")
    display_name = user.get("global_name") or user.get("username") or "User"

    guild_meta   = db.get_guild_meta(guild_id) or {}
    guild_name   = guild_meta.get("name", "Server")
    member_count = guild_meta.get("member_count", "???")

    # ── Avatar người dùng hiện tại (đúng như lúc gửi thật) ──────────────────
    avatar_bytes = None
    if avatar_url:
        try:
            r = requests.get(avatar_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}, timeout=8)
            if r.status_code == 200:
                avatar_bytes = r.content
        except Exception:
            pass

    # ── Ảnh nền: tải phía SERVER (không vướng mixed-content/CORS như browser) ─
    bg_bytes = None
    if bg_url:
        if not _auth.is_safe_http_url(bg_url):
            return None, ("URL ảnh nền không hợp lệ (chỉ cho phép http/https công khai).", 400)
        bg_bytes = _auth.safe_download_image(bg_url, max_bytes=5 * 1024 * 1024, timeout=8.0)
        if not bg_bytes:
            return None, ("Không tải được ảnh nền từ URL này — kiểm tra link còn sống và dung lượng < 5MB.", 400)
        try:
            import io as _io
            from PIL import Image as _PILImage
            _PILImage.open(_io.BytesIO(bg_bytes)).verify()
        except Exception:
            return None, ("Link không phải ảnh trực tiếp — mở ảnh rồi chuột phải chọn “Copy image address”.", 400)

    try:
        try:
            from bot.card_generator import _render_card
        except (ImportError, ModuleNotFoundError):
            from card_generator import _render_card
        if card_type == "welcome":
            buf = _render_card(
                avatar_bytes  = avatar_bytes,
                top_label     = f"Member #{member_count}",
                username      = f"Welcome {display_name}",
                preposition   = "to",
                server_name   = guild_name,
                accent_color  = (0, 132, 255),    # Ignored now
                accent_color2 = (0, 212, 255),    # Ignored now
                bg_bytes      = bg_bytes,
            )
        else:
            buf = _render_card(
                avatar_bytes  = avatar_bytes,
                top_label     = "Sad to see you go!",
                username      = f"Goodbye {display_name}",
                preposition   = "from",
                server_name   = guild_name,
                accent_color  = (237, 66, 69),    # Ignored now
                accent_color2 = (255, 120, 120),  # Ignored now
                bg_bytes      = bg_bytes,
            )
    except Exception as e:
        return None, (f"Lỗi tạo card: {e}", 500)
    return buf, None


@api.route("/guild/<guild_id>/send-test-card", methods=["POST"])
@limiter.limit("10/minute")
def send_test_card(guild_id: str):
    """Generate and send a welcome/goodbye banner card using the real logged-in user."""
    err = _require_guild_access(guild_id)
    if err:
        return err

    data      = request.json or {}
    card_type = data.get("type", "welcome")   # "welcome" | "goodbye"

    settings   = db.get_guild_settings(guild_id)
    channel_id = settings.get(f"{card_type}_channel_id")
    if not channel_id:
        return jsonify({"error": f"Chưa chọn kênh {card_type}"}), 400

    ch_err = _require_channel_in_guild(guild_id, channel_id)
    if ch_err:
        return ch_err

    # Retrieve current unsaved state from frontend, or fallback to saved settings
    use_embed = data.get("use_embed")
    if use_embed is None:
        use_embed = bool(settings.get(f"{card_type}_use_embed", 1))

    custom_msg = data.get("message")
    if custom_msg is None:
        custom_msg = settings.get(f"{card_type}_message")

    # ── Real user from session ──────────────────────────────────────────────
    from flask import session as flask_session
    user        = flask_session.get("user", {})
    avatar_url  = flask_session.get("avatar", "")
    # global_name is the display name (e.g. "Nam"); fallback to username
    display_name = user.get("global_name") or user.get("username") or "User"

    # ── Guild info ─────────────────────────────────────────────────────────
    guild_meta   = db.get_guild_meta(guild_id) or {}
    guild_name   = guild_meta.get("name", "Server")
    member_count = guild_meta.get("member_count", "???")

    # ── Format message ─────────────────────────────────────────────────────
    user_id_str = user.get("id", "000")
    def format_msg(text, default_text):
        if not text:
            return default_text
        text = text.replace("{user}", f"<@{user_id_str}>")
        text = text.replace("{user_name}", display_name)
        text = text.replace("{server}", guild_name)
        text = text.replace("{member_count}", str(member_count))
        text = text.replace("{user_id}", user_id_str)
        return text

    if card_type == "welcome":
        raw_msg = custom_msg or "👋 **{user_name}** đã tham gia **{server}**!"
        content_msg = format_msg(raw_msg, f"👋 **{display_name}** đã tham gia **{guild_name}**!")
    else:
        raw_msg = custom_msg or "👋 **{user_name}** đã rời khỏi **{server}**."
        content_msg = format_msg(raw_msg, f"👋 **{display_name}** đã rời khỏi **{guild_name}**.")

    # ── Generate card if enabled (dùng CHUNG helper với card-preview) ──────
    buf = None
    if use_embed:
        # bg_url từ frontend (trạng thái chưa lưu), fallback về DB
        bg_url = data.get("bg_url")
        if bg_url is None:
            bg_url = settings.get(f"{card_type}_bg_url")
        buf, card_err = _build_test_card(card_type, guild_id, bg_url)
        if card_err:
            return jsonify({"error": card_err[0]}), card_err[1]

    # ── Send to Discord ────────────────────────────────────────────────────
    try:
        req_kwargs = {
            "headers": {"Authorization": f"Bot {config.TOKEN}"},
            "data": {"content": content_msg},
            "timeout": 15
        }
        if buf:
            req_kwargs["files"] = {"files[0]": (f"{card_type}.png", buf, "image/png")}

        resp = requests.post(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            **req_kwargs
        )
        if resp.status_code in (200, 201):
            return jsonify({"ok": True})
        try:
            err_msg = resp.json().get("message", resp.text)
        except Exception:
            err_msg = resp.text
        return jsonify({"error": err_msg}), resp.status_code
    except Exception as exc:
        logger.warning("[API] send panel error: %s", exc)
        return jsonify({"error": "internal_error"}), 500


@api.route("/guild/<guild_id>/embed-image-preview")
@limiter.limit("120/minute")
def embed_image_preview(guild_id: str):
    """Authenticated same-origin raster preview, never relay active SVG/HTML."""
    err = _require_guild_access(guild_id)
    if err:
        return err
    from io import BytesIO
    from PIL import Image
    body = _auth.safe_download_image(request.args.get("url", ""), max_bytes=2 * 1024 * 1024, timeout=8.0)
    if body is None:
        return jsonify({"error": "embeds.image_preview_failed"}), 400
    try:
        class BoundedOutput(BytesIO):
            def write(self, data):
                if self.tell() + len(data) > 2 * 1024 * 1024:
                    raise ValueError("Preview too large")
                return super().write(data)
        with Image.open(BytesIO(body)) as image:
            if image.format not in {"PNG", "JPEG", "WEBP", "GIF"} or image.width * image.height > 4_000_000:
                raise ValueError("Unsupported raster")
            image.verify()
        with Image.open(BytesIO(body)) as image:
            output = BoundedOutput()
            image.convert("RGBA").save(output, format="PNG")
        return Response(output.getvalue(), mimetype="image/png", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })
    except Exception:
        return jsonify({"error": "embeds.image_preview_failed"}), 400


# ─── Welcome/Goodbye: xem trước PNG thẻ (đồng bộ 100% với lúc bot gửi) ──────────────

@api.route("/guild/<guild_id>/welcome-card-preview")
@limiter.limit("120/minute")
def welcome_card_preview(guild_id: str):
    """Trả PNG thẻ welcome/goodbye render bằng ĐÚNG _render_card mà bot dùng.

    Preview panel giờ hiển thị ẢNH THẬT sẽ gửi vào Discord — kể cả URL ảnh nền
    http:// (server tự tải nên không vướng mixed-content như trình duyệt).
    """
    err = _require_guild_access(guild_id)
    if err:
        return err

    card_type = request.args.get("type", "welcome")
    if card_type not in ("welcome", "goodbye"):
        card_type = "welcome"
    bg_url = (request.args.get("bg_url") or "").strip() or None

    buf, card_err = _build_test_card(card_type, guild_id, bg_url)
    if card_err:
        return jsonify({"error": card_err[0]}), card_err[1]
    if not buf:
        return jsonify({"error": "Không tạo được thẻ xem trước."}), 500

    return Response(buf.getvalue(), mimetype="image/png", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": "inline; filename=card-preview.png",
    })


# ─── i18n: Guild Language ────────────────────────────────────────────────────────────

@api.route("/guild/<guild_id>/language", methods=["POST"])
def set_guild_language_api(guild_id: str):
    """
    Cập nhật ngôn ngữ bot cho Guild (lưu vào DB).
    Độc lập với session['ui_lang'] — không thay đổi ngôn ngữ giao diện web của user.
    """
    err = _require_guild_access(guild_id)
    if err:
        return err

    data = request.json or {}
    lang_code = data.get("language", "vi").lower().strip()
    supported = i18n_manager.get_supported_languages()

    if lang_code not in supported:
        return jsonify({
            "error": f"Unsupported language '{lang_code}'. Supported: {list(supported.keys())}"
        }), 400

    db.set_guild_language(guild_id, lang_code)
    # DO NOT set session["ui_lang"] — the two are intentionally separate
    return jsonify({"ok": True, "language": lang_code, "label": supported[lang_code]})
