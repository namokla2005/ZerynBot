"""
public.py — Route công khai: landing page, OAuth Discord, pháp lý, health, docs.
"""

import os
import sys
from urllib.parse import urlparse

# File nằm ở dashboard/blueprints/ → cần 3 cấp dirname để tới repo root
_V2_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _V2_DIR)
sys.path.insert(0, os.path.join(_V2_DIR, "bot"))  # cho commands_data, card_generator, checks...

import json
import secrets
import time as _time
from datetime import datetime, timezone

from flask import Blueprint, flash, get_flashed_messages, jsonify, redirect, render_template, request, session, url_for

import config
from i18n import i18n as i18n_manager
from dashboard.auth import (
    exchange_code,
    get_avatar_url,
    get_manageable_guilds,
    get_oauth2_url,
    get_user,
    revoke_access_token,
    store_access_token,
)
from dashboard.extensions import limiter

bp = Blueprint("public", __name__)


@bp.route("/")
def index():
    return render_template("landing.html", invite_url=url_for("public.invite"))

@bp.route("/invite")
def invite():
    client_id = config.CLIENT_ID
    url = f"https://discord.com/api/oauth2/authorize?client_id={client_id}&permissions=8&scope=bot%20applications.commands"
    return redirect(url)

@bp.route("/tos")
def tos():
    return render_template("tos.html")

@bp.route("/privacy")
def privacy():
    return render_template("privacy.html")

def _login_lang() -> str:
    return session.get("ui_lang", "vi")


def _flash_login_error(key: str) -> None:
    flash(i18n_manager.translate(_login_lang(), key), "error")


@bp.route("/login")
@limiter.limit("20/minute")
def login():
    if "user" in session:
        return redirect(url_for("guild.home"))
    ui_lang = _login_lang()
    login_errors = []
    for category, message in get_flashed_messages(with_categories=True):
        # web_helpers._expire_session flashes a fixed Vietnamese sentence before
        # redirecting here; translate it for the current UI language.
        if category == "error" and message == "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.":
            message = i18n_manager.translate(ui_lang, "login.error_session_expired")
        login_errors.append((category, message))
    # Sinh state chống Login CSRF — phải khớp khi Discord redirect về /callback
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    return render_template(
        "login.html",
        oauth_url=get_oauth2_url(state=state),
        login_errors=login_errors,
    )


@bp.route("/callback")
@limiter.limit("30/minute")
def callback():
    # P0.2: bắt buộc kiểm tra state chống CSRF cho OAuth flow
    expected_state = session.pop("oauth_state", None)
    returned_state = request.args.get("state")

    # Người dùng bấm "Huỷ" trên trang xác thực Discord → Discord trả ?error=...
    oauth_error = request.args.get("error")
    if oauth_error:
        logger_key = "login.error_cancelled" if oauth_error == "access_denied" else "login.error_oauth_failed"
        _flash_login_error(logger_key)
        return redirect(url_for("public.login"))

    if not expected_state or not returned_state or not secrets.compare_digest(
        str(expected_state), str(returned_state)
    ):
        _flash_login_error("login.error_session_expired")
        return redirect(url_for("public.login"))

    code = request.args.get("code")
    if not code:
        _flash_login_error("login.error_oauth_failed")
        return redirect(url_for("public.login"))
    try:
        token_data   = exchange_code(code)
        access_token = token_data["access_token"]
        user         = get_user(access_token)
        guilds       = get_manageable_guilds(access_token)
        avatar       = get_avatar_url(user)
        # Cookie chỉ mang con trỏ ngẫu nhiên; access token thật nằm trong vault của
        # tiến trình dashboard (Flask ký chứ không mã hóa session).
        token_id     = store_access_token(access_token)
        session.permanent = True  # áp dụng PERMANENT_SESSION_LIFETIME
        session["auth_at"]      = _time.time()
        session["oauth_token_id"] = token_id
        session["guilds"]       = guilds
        session["guilds_fetched_at"] = _time.time()
        session["avatar"]       = avatar
        # Gán "user" CUỐI CÙNG: các route khác chỉ kiểm tra khoá này để coi là đã
        # đăng nhập, nên nếu bước trước ném lỗi thì session không được dính user dở dang.
        session["user"]         = user
    except Exception:
        # Không đưa nội dung ngoại lệ thô (có thể chứa token/URL nội bộ) lên trang.
        import logging
        session.pop("user", None)
        logging.getLogger("BotV2.Dashboard").warning(
            "Đăng nhập Discord OAuth thất bại", exc_info=True
        )
        _flash_login_error("login.error_oauth_failed")
        return redirect(url_for("public.login"))
    return redirect(url_for("guild.home"))

@bp.route("/logout")
def logout():
    # Trước đây chỉ xóa session phía mình — token đã lộ (copy cookie, máy dùng chung)
    # vẫn dùng được tới khi Discord hết hạn.
    revoke_access_token()
    session.clear()
    return redirect(url_for("public.login"))

@bp.route("/ui/language/<lang_code>")
def set_ui_language(lang_code: str):
    """
    Đổi ngôn ngữ giao diện web (session-based).
    Độc lập với ngôn ngữ bot trong guild (DB) — thay đổi cái này không ảnh hưởng cái kia.
    """
    if lang_code in i18n_manager.get_supported_languages():
        session["ui_lang"] = lang_code
    # Chỉ quay lại referrer cùng origin; tránh open redirect qua header.
    ref = request.referrer or ""
    if ref and urlparse(ref).netloc == urlparse(request.host_url).netloc:
        return redirect(ref)
    return redirect(url_for("guild.home"))

HEALTH_MAX_STALE_SECONDS = 180  # bot gửi heartbeat mỗi 60s; 3 nhịp lỗi = coi như chết


def _health_is_fresh(data: dict) -> bool:
    """`online: true` chỉ có nghĩa nếu heartbeat còn mới.

    Bot từng chỉ ghi health.json khi mất/kết nối lại, nên một tiến trình bị treo (event
    loop block) vẫn để nguyên trạng thái online và /health trả 200 vĩnh viễn — watchdog
    vì thế không bao giờ restart. Bot sống ghi lại mỗi 60 giây.
    """
    stamp = data.get("last_change")
    if not stamp:
        return False
    try:
        raw = str(stamp).replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return (_time.time() - dt.timestamp()) <= HEALTH_MAX_STALE_SECONDS


@bp.route("/health")
def health():
    # `_V2_DIR` là repo root (xem preamble) — KHÔNG tính theo __file__ của blueprint,
    # vì file này nằm sâu thêm một cấp (dashboard/blueprints/).
    health_file = os.environ.get("ZERYN_HEALTH_FILE") or os.path.join(_V2_DIR, "data", "health.json")
    data = {"online": False, "pid": None, "last_ready": None, "last_change": None}
    try:
        with open(health_file, "r", encoding="utf-8") as f:
            data.update(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass  # bot chưa ghi file / file hỏng → offline
    fresh = _health_is_fresh(data)
    online = bool(data.get("online")) and fresh
    if data.get("online") and not fresh:
        data["stale"] = True
        data["reason"] = f"heartbeat older than {HEALTH_MAX_STALE_SECONDS}s"
    data["online"] = online
    status_code = 200 if online else 503
    return jsonify(data), status_code

@bp.route("/commands")
def commands_page():
    """`/commands` duoc /botinfo + 2 nut lien ket trong /help tro thang nay tu khi
    viet lenh, nhung route that cua trung tam lenh la `/docs` -> 404 cho ngu dung.
    Giu URL cu hoat dong, `/docs` van la URL chuan (url_for khong doi trang)."""
    return redirect(url_for("public.docs_page"), code=308)


@bp.route("/docs")
def docs_page():
    """Trang Tài Liệu Hướng Dẫn & Danh Mục toàn bộ lệnh (Public, Đa ngôn ngữ, Preview tương tác)."""
    from dashboard.commands_catalog import get_localized_commands_data
    ui_lang = session.get("ui_lang", "vi")
    localized_data = get_localized_commands_data(ui_lang)
    total = sum(len(c["commands"]) for c in localized_data)
    return render_template(
        "docs.html",
        commands_data=localized_data,
        total_count=total,
        current_ui_lang=ui_lang
    )
