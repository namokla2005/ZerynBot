"""
music.py — Route trang nhạc & quản lý playlist của dashboard.
"""

import os
import sys

# File nằm ở dashboard/blueprints/ → cần 3 cấp dirname để tới repo root
_V2_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _V2_DIR)
sys.path.insert(0, os.path.join(_V2_DIR, "bot"))  # cho commands_data, card_generator, checks...

import sqlite3

from flask import Blueprint, flash, jsonify, redirect, render_template, request, session, url_for

import database as db
from i18n import tr
from dashboard.web_helpers import _server_ctx, fetch_track_info_simple, guild_access_required

bp = Blueprint("music", __name__)


@bp.route("/dashboard/<guild_id>/music")
@guild_access_required
def server_music(guild_id: str):
    import shutil
    try:
        import davey
        has_davey = True
    except ImportError:
        has_davey = False

    has_ffmpeg = shutil.which("ffmpeg") is not None
    settings = db.get_guild_settings(guild_id) or {}
    music_mode_247 = bool(settings.get("music_mode_247"))
    try:
        music_inactivity_timeout = int(settings.get("music_inactivity_timeout") or 180)
    except (TypeError, ValueError):
        music_inactivity_timeout = 180
    if music_inactivity_timeout <= 0:
        music_inactivity_timeout = 180
    playlists = db.get_playlists(guild_id)
    # Top bài hát được nghe nhiều nhất (nguồn: guild_stats event_type='music_play')
    top_songs = db.get_top_played_songs(guild_id, limit=10)
    
    grouped_playlists = {}
    for pl in playlists:
        c_id = pl.get("creator_id") or "Unknown"
        c_name = pl.get("creator_name") or "Hệ thống"
        if c_id not in grouped_playlists:
            grouped_playlists[c_id] = {"name": c_name, "playlists": []}
        grouped_playlists[c_id]["playlists"].append(pl)

    return render_template("music.html", **_server_ctx(
        guild_id, "music",
        has_davey=has_davey,
        has_ffmpeg=has_ffmpeg,
        music_mode_247=music_mode_247,
        music_inactivity_timeout=music_inactivity_timeout,
        grouped_playlists=grouped_playlists,
        top_songs=top_songs,
    ))


@bp.route("/dashboard/<guild_id>/music/settings", methods=["POST"])
@guild_access_required
def save_music_settings(guild_id: str):
    mode_247 = request.form.get("music_mode_247", "").strip().lower() in ("1", "true", "on", "yes")
    raw_minutes = (request.form.get("music_inactivity_minutes") or "").strip()
    try:
        minutes = int(raw_minutes) if raw_minutes else 3
    except (TypeError, ValueError):
        minutes = 3
    minutes = max(1, min(60, minutes))
    lang = session.get("ui_lang", "vi")
    try:
        db.upsert_guild(
            guild_id,
            music_mode_247=int(mode_247),
            music_inactivity_timeout=minutes * 60,
        )
    except Exception:
        flash(tr(lang, "music.settings_error", default="Could not save music settings."), "error")
        return redirect(url_for("music.server_music", guild_id=guild_id))
    flash(tr(lang, "music.settings_saved", default="Music settings saved."), "success")
    return redirect(url_for("music.server_music", guild_id=guild_id))

@bp.route("/dashboard/<guild_id>/music/playlist/create", methods=["POST"])
@guild_access_required
def create_playlist_route(guild_id: str):
    from database.music import normalize_playlist_name
    raw_name = request.form.get("playlist_name", "").strip()
    key = normalize_playlist_name(raw_name)
    if not key:
        flash("❌ Tên playlist không được để trống!", "error")
    elif db.get_playlist_by_name(guild_id, raw_name):
        # Cùng quy tắc chuẩn hóa với slash command để "Mix" và "mix" không tạo trùng.
        flash(f"❌ Bạn đã có playlist trùng tên **{raw_name}**!", "error")
    else:
        name = " ".join(raw_name.split())
        user = session.get("user", {})
        creator_id = user.get("id", "")
        creator_name = user.get("global_name") or user.get("username", "Unknown")
        db.create_playlist(guild_id, name, creator_id, creator_name)
        flash(f"✅ Đã tạo playlist '{name}'!", "success")
    return redirect(url_for("music.server_music", guild_id=guild_id))

@bp.route("/dashboard/<guild_id>/music/playlist/<int:playlist_id>/delete", methods=["POST"])
@guild_access_required
def delete_playlist_route(guild_id: str, playlist_id: int):
    playlist = db.get_playlist(playlist_id)
    user = session.get("user", {})
    if playlist and str(playlist.get("guild_id")) == str(guild_id):
        if playlist.get("creator_id") and str(playlist.get("creator_id")) != str(user.get("id")):
            flash("❌ Bạn không có quyền xóa playlist của người khác!", "error")
        else:
            db.delete_playlist(playlist_id, guild_id)
            flash(f"✅ Đã xóa playlist '{playlist.get('name')}'!", "success")
    else:
        flash("❌ Không tìm thấy playlist!", "error")
    return redirect(url_for("music.server_music", guild_id=guild_id))

@bp.route("/dashboard/<guild_id>/music/playlist/<int:playlist_id>/add", methods=["POST"])
@guild_access_required
def add_track_route(guild_id: str, playlist_id: int):
    playlist = db.get_playlist(playlist_id)
    user = session.get("user", {})
    # Mỗi nhánh từ chối PHẢI return. Trước đây nhánh "playlist không thuộc guild" chỉ
    # flash rồi rơi thẳng xuống dưới -> admin server A thêm được bài vào playlist của
    # server B (cross-tenant write).
    if not playlist or str(playlist.get("guild_id")) != str(guild_id):
        flash("❌ Không tìm thấy playlist trong server này!", "error")
        return redirect(url_for("music.server_music", guild_id=guild_id))
    if playlist.get("creator_id") and str(playlist.get("creator_id")) != str(user.get("id")):
        flash("❌ Bạn không có quyền thêm bài hát vào playlist của người khác!", "error")
        return redirect(url_for("music.server_music", guild_id=guild_id))

    query = request.form.get("track_query", "").strip()
    if not query:
        flash("❌ Vui lòng nhập link hoặc tên bài hát!", "error")
    else:
        track_info = fetch_track_info_simple(query)
        # guild_id được truyền xuống tầng DB để chính SQL chặn ghi chéo server,
        # không chỉ dựa vào nhánh if ở trên.
        if db.add_track_to_playlist(playlist_id, track_info, guild_id) == 0:
            flash("❌ Không thêm được bài hát — playlist không hợp lệ!", "error")
        else:
            flash(f"✅ Đã thêm '{track_info['title']}' vào playlist!", "success")
    return redirect(url_for("music.server_music", guild_id=guild_id))

@bp.route("/dashboard/<guild_id>/music/playlist/track/<int:track_id>/delete", methods=["POST"])
@guild_access_required
def delete_track_route(guild_id: str, track_id: int):
    # Kiểm ownership: track phải thuộc playlist của ĐÚNG guild này (chống xóa chéo server)
    playlist = db.get_playlist_of_track(track_id)
    user = session.get("user", {})
    if not playlist or str(playlist.get("guild_id")) != str(guild_id):
        flash("❌ Không tìm thấy bài hát trong server này!", "error")
        return redirect(url_for("music.server_music", guild_id=guild_id))
    if playlist.get("creator_id") and str(playlist.get("creator_id")) != str(user.get("id")):
        flash("❌ Bạn không có quyền xóa bài trong playlist của người khác!", "error")
        return redirect(url_for("music.server_music", guild_id=guild_id))
    db.delete_track_from_playlist(track_id)
    flash("✅ Đã xóa bài hát khỏi playlist!", "success")
    return redirect(url_for("music.server_music", guild_id=guild_id))
