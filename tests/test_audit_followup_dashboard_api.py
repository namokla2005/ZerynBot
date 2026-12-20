"""Hoi quy cho 5 loi audit dashboard API/auth (WEB-3, WEBX1-2, WEBX1-5, WEBX2-4, WEBX2-5).

Moi test chay Flask test client + SQLite tam (fixture temp_db), mock dung cac
loi goi Discord HTTP — khong dung mang, khong doc .env, khong cham DB that.
"""
import sqlite3
from types import SimpleNamespace

import pytest

from conftest import MOCK_GUILD_ID, MOCK_USER_ID, authed_client, login, set_csrf_token

GID = MOCK_GUILD_ID


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text or str(self._payload)

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        return self._payload


# ─── WEB-3: Temp Voice fallback thieu loai kenh ──────────────────────────────

def _insert_channels(db_file, rows):
    with sqlite3.connect(db_file) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO guild_channels (guild_id, channel_id, channel_name, channel_type) "
            "VALUES (?, ?, ?, ?)",
            [(GID, cid, name, ctype) for cid, name, ctype in rows],
        )


def test_web3_local_fallback_requires_text_voice_category(temp_db, monkeypatch):
    import database as db
    from dashboard import auth

    monkeypatch.setattr(auth.config, "TOKEN", "test-token")
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    auth._channel_cache.clear()

    _insert_channels(temp_db, [("100", "general", 0)])
    assert auth.get_guild_channel_ids(GID) is None, (
        "fallback chỉ có kênh chữ (thiếu voice/category) phải fail-closed"
    )

    _insert_channels(temp_db, [("200", "hub", 2), ("300", "rooms", 4)])
    ids = auth.get_guild_channel_ids(GID)
    assert ids is not None and {"100", "200", "300"} <= ids

    # REST 200 authoritative van hoat dong nhu cu.
    auth._channel_cache.clear()
    monkeypatch.setattr(
        auth.requests, "get",
        lambda *a, **k: FakeResponse(200, [{"id": "555", "type": 2}]),
    )
    assert auth.get_guild_channel_ids(GID) == {"555"}


def test_web3_tempvoice_save_stops_when_backup_incomplete_and_preserves_old(
    client, temp_db, monkeypatch
):
    import database as db
    from dashboard import auth

    db.update_tempvoice_settings(GID, 1, "voice-old", "cat-old", "🔊 {user}", 5)
    _insert_channels(temp_db, [("100", "general", 0)])
    monkeypatch.setattr(auth.config, "TOKEN", "test-token")
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: FakeResponse(503, {"message": "down"}))
    auth._channel_cache.clear()
    token = authed_client(client)

    resp = client.post(
        f"/dashboard/{GID}/tempvoice",
        data={
            "enabled": "1",
            "hub_channel_id": "voice-old",
            "category_id": "cat-old",
            "name_template": "🔊 {user}",
            "default_limit": "10",
        },
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code in (200, 302)
    saved = db.get_tempvoice_settings(GID)
    assert saved["hub_channel_id"] == "voice-old"
    assert saved["category_id"] == "cat-old"
    assert saved["default_limit"] == 5, "không được ghi đè cấu hình khi chưa xác minh được kênh"


def test_web3_tempvoice_save_keeps_selected_hub_and_category_with_full_backup(
    client, temp_db, monkeypatch
):
    import database as db
    from dashboard import auth

    db.update_tempvoice_settings(GID, 0, "", "", "🔊 {user}", 0)
    _insert_channels(temp_db, [
        ("100", "general", 0),
        ("voice-old", "hub", 2),
        ("cat-old", "rooms", 4),
    ])
    monkeypatch.setattr(auth.config, "TOKEN", "test-token")
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: FakeResponse(503, {"message": "down"}))
    auth._channel_cache.clear()
    token = authed_client(client)

    resp = client.post(
        f"/dashboard/{GID}/tempvoice",
        data={
            "enabled": "1",
            "hub_channel_id": "voice-old",
            "category_id": "cat-old",
            "name_template": "🔊 {user}",
            "default_limit": "8",
        },
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code in (200, 302)
    saved = db.get_tempvoice_settings(GID)
    assert saved["hub_channel_id"] == "voice-old"
    assert saved["category_id"] == "cat-old"
    assert saved["default_limit"] == 8


def test_web3_empty_selection_is_not_treated_as_unverifiable(client, temp_db, monkeypatch):
    import database as db
    from dashboard import auth

    db.update_tempvoice_settings(GID, 1, "voice-old", "cat-old", "🔊 {user}", 5)
    auth._channel_cache.clear()
    monkeypatch.setattr(auth.requests, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    token = authed_client(client)

    resp = client.post(
        f"/dashboard/{GID}/tempvoice",
        data={"enabled": "1", "hub_channel_id": "", "category_id": "", "default_limit": "0"},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code in (200, 302)
    saved = db.get_tempvoice_settings(GID)
    assert not saved["hub_channel_id"] and not saved["category_id"]


# ─── WEBX1-2: Ticket resend khong duoc xoa panel cu truoc khi co ban thay the ─

def _ticket_panel(db):
    panel_id = db.save_ticket_panel(
        GID,
        {"name": "HoTro", "channel_id": "10", "title": "Support", "description": "Open ticket"},
        [{"label": "Open", "category_id": "1", "style": "primary"}],
    )
    assert db.update_panel_message_id(panel_id, GID, "90") is True
    return panel_id


@pytest.fixture()
def api_client(client, temp_db, monkeypatch):
    import database as db
    from dashboard import api as routes
    from dashboard import auth

    monkeypatch.setattr(auth, "channel_belongs_to_guild", lambda g, c: str(g) == GID and str(c) == "10")
    token = authed_client(client)
    client.environ_base["HTTP_X_CSRF_TOKEN"] = token
    return client, db, routes


def test_webx1_2_ticket_resend_edits_same_message_in_place(api_client, monkeypatch):
    client, db, routes = api_client
    panel_id = _ticket_panel(db)
    calls = []

    def fake_patch(url, **kwargs):
        calls.append(("patch", url))
        return FakeResponse(200, {"id": "90"})

    monkeypatch.setattr(routes.requests, "patch", fake_patch)
    monkeypatch.setattr(routes.requests, "post", lambda *a, **k: calls.append(("post", a)) or FakeResponse(500))
    monkeypatch.setattr(routes.requests, "delete", lambda *a, **k: calls.append(("delete", a)) or FakeResponse(204))

    resp = client.post(f"/api/guild/{GID}/tickets/{panel_id}/send")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True and body["edited"] is True and body["message_id"] == "90"
    assert [c[0] for c in calls] == ["patch"]
    assert db.get_ticket_panel(panel_id, GID)["message_id"] == "90"


def test_webx1_2_ticket_replacement_posts_binds_then_deletes_old(api_client, monkeypatch):
    client, db, routes = api_client
    panel_id = _ticket_panel(db)
    events = []

    monkeypatch.setattr(routes.requests, "patch", lambda url, **k: FakeResponse(404, {"message": "Unknown Message"}))
    monkeypatch.setattr(
        routes.requests, "post",
        lambda url, **k: events.append(("post", url)) or FakeResponse(201, {"id": "91"}),
    )
    monkeypatch.setattr(
        routes.requests, "delete",
        lambda url, **k: events.append(("delete", url)) or FakeResponse(204),
    )

    resp = client.post(f"/api/guild/{GID}/tickets/{panel_id}/send")
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "message_id": "91", "replaced": True}
    assert [e[0] for e in events] == ["post", "delete"]
    assert events[1][1].endswith("/messages/90")
    assert db.get_ticket_panel(panel_id, GID)["message_id"] == "91"


def test_webx1_2_ticket_post_rejected_keeps_existing_panel_and_message(api_client, monkeypatch):
    client, db, routes = api_client
    panel_id = _ticket_panel(db)
    deletes = []

    monkeypatch.setattr(routes.requests, "patch", lambda url, **k: FakeResponse(404, {"message": "Unknown Message"}))
    monkeypatch.setattr(routes.requests, "post", lambda url, **k: FakeResponse(429, {"message": "rate limited"}))
    monkeypatch.setattr(routes.requests, "delete", lambda url, **k: deletes.append(url) or FakeResponse(204))

    resp = client.post(f"/api/guild/{GID}/tickets/{panel_id}/send")
    assert resp.status_code == 429
    assert deletes == [], "không được xoá tin cũ khi Discord từ chối đăng bản thay thế"
    panel = db.get_ticket_panel(panel_id, GID)
    assert panel["message_id"] == "90"
    assert panel["title"] == "Support"


def test_webx1_2_ticket_cleanup_failure_is_reported_separately(api_client, monkeypatch):
    client, db, routes = api_client
    panel_id = _ticket_panel(db)

    monkeypatch.setattr(routes.requests, "patch", lambda url, **k: FakeResponse(404, {"message": "Unknown Message"}))
    monkeypatch.setattr(routes.requests, "post", lambda url, **k: FakeResponse(201, {"id": "91"}))
    monkeypatch.setattr(routes.requests, "delete", lambda url, **k: FakeResponse(500, {"message": "boom"}))

    resp = client.post(f"/api/guild/{GID}/tickets/{panel_id}/send")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True and body["message_id"] == "91"
    assert body["cleanup_error"] == "old_message_not_deleted"
    assert db.get_ticket_panel(panel_id, GID)["message_id"] == "91"


def test_webx1_2_ticket_conflict_does_not_overwrite_newer_panel(api_client, monkeypatch):
    client, db, routes = api_client
    panel_id = _ticket_panel(db)
    deletes = []

    monkeypatch.setattr(routes.requests, "patch", lambda url, **k: FakeResponse(404, {"message": "Unknown Message"}))

    def fake_post(url, **kwargs):
        # Another admin saves a newer panel revision while Discord is posting.
        db.save_ticket_panel(
            GID,
            {"id": panel_id, "name": "HoTru", "channel_id": "10", "title": "Changed", "description": "new"},
            [{"label": "Open", "category_id": "1", "style": "primary"}],
        )
        return FakeResponse(201, {"id": "91"})

    monkeypatch.setattr(routes.requests, "post", fake_post)
    monkeypatch.setattr(routes.requests, "delete", lambda url, **k: deletes.append(url) or FakeResponse(204))

    resp = client.post(f"/api/guild/{GID}/tickets/{panel_id}/send")
    assert resp.status_code == 409
    assert resp.get_json()["code"] == "ticket_panel_conflict"
    assert deletes == [f"https://discord.com/api/v10/channels/10/messages/91"]
    panel = db.get_ticket_panel(panel_id, GID)
    assert panel["title"] == "Changed" and panel["message_id"] == "90"


# ─── WEBX1-5: Reaction Roles phai kiem tra tung PUT reaction ──────────────────

def _reaction_panel(db, emojis=("🍎", "🍌")):
    panel_id = db.save_reaction_roles_panel(
        GID,
        {"name": "RR", "channel_id": "10", "mode": "reaction", "title": "Pick roles"},
        [{"emoji": emoji, "role_id": str(20 + i), "label": ""} for i, emoji in enumerate(emojis)],
    )
    assert db.update_reaction_roles_message_id(panel_id, GID, "90") is True
    return panel_id


def test_webx1_5_reaction_put_failure_keeps_old_and_cleans_incomplete(api_client, monkeypatch):
    from dashboard import web_helpers

    client, db, routes = api_client
    panel_id = _reaction_panel(db)
    monkeypatch.setattr(web_helpers, "_assignment_roles", lambda g, roles: [])
    events = []
    put_calls = []

    def fake_post(url, **kwargs):
        events.append(("post", url))
        return FakeResponse(201, {"id": "91"})

    def fake_put(url, **kwargs):
        put_calls.append(url)
        if len(put_calls) == 1:
            return FakeResponse(204)
        return FakeResponse(400, {"message": "Unknown Emoji"})

    monkeypatch.setattr(routes.requests, "post", fake_post)
    monkeypatch.setattr(routes.requests, "put", fake_put)
    monkeypatch.setattr(routes.requests, "delete", lambda url, **k: events.append(("delete", url)) or FakeResponse(204))

    with client.session_transaction() as s:
        s["ui_lang"] = "en"
    resp = client.post(f"/api/guild/{GID}/reactionroles/{panel_id}/send")
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["code"] == "reaction_add_failed"
    assert body["emoji"] == "🍌"
    assert body["failed_emojis"] == ["🍌"]
    assert "Could not add reactions" in body["error"]

    # Panel cu con nguyen; tin moi chua hoan tat bi don.
    assert db.get_reaction_roles_panel(panel_id, GID)["message_id"] == "90"
    assert events == [
        ("post", "https://discord.com/api/v10/channels/10/messages"),
        ("delete", "https://discord.com/api/v10/channels/10/messages/91"),
    ], "khong duoc xoa tin cu hay chuyen lien ket khi PUT reaction that bai"


def test_webx1_5_reaction_all_puts_ok_then_binds_and_replaces(api_client, monkeypatch):
    from dashboard import web_helpers

    client, db, routes = api_client
    panel_id = _reaction_panel(db)
    monkeypatch.setattr(web_helpers, "_assignment_roles", lambda g, roles: [])
    events = []
    monkeypatch.setattr(
        routes.requests, "post",
        lambda url, **k: events.append(("post", url)) or FakeResponse(201, {"id": "91"}),
    )
    monkeypatch.setattr(
        routes.requests, "put",
        lambda url, **k: events.append(("put", url)) or FakeResponse(204),
    )
    monkeypatch.setattr(
        routes.requests, "delete",
        lambda url, **k: events.append(("delete", url)) or FakeResponse(204),
    )

    resp = client.post(f"/api/guild/{GID}/reactionroles/{panel_id}/send")
    assert resp.status_code == 200
    assert resp.get_json()["message_id"] == "91"
    assert [e[0] for e in events] == ["post", "put", "put", "delete"]
    assert events[-1][1].endswith("/messages/90")
    assert db.get_reaction_roles_panel(panel_id, GID)["message_id"] == "91"


def test_webx1_5_reaction_put_exception_returns_error_and_preserves_old(api_client, monkeypatch):
    from dashboard import web_helpers

    client, db, routes = api_client
    panel_id = _reaction_panel(db)
    monkeypatch.setattr(web_helpers, "_assignment_roles", lambda g, roles: [])
    deletes = []
    monkeypatch.setattr(routes.requests, "post", lambda url, **k: FakeResponse(201, {"id": "91"}))

    def fake_put(url, **kwargs):
        raise RuntimeError("Discord down")

    monkeypatch.setattr(routes.requests, "put", fake_put)
    monkeypatch.setattr(routes.requests, "delete", lambda url, **k: deletes.append(url) or FakeResponse(204))

    resp = client.post(f"/api/guild/{GID}/reactionroles/{panel_id}/send")
    assert resp.status_code == 502
    assert resp.get_json()["code"] == "reaction_add_failed"
    assert db.get_reaction_roles_panel(panel_id, GID)["message_id"] == "90"
    assert deletes == ["https://discord.com/api/v10/channels/10/messages/91"]


# ─── WEBX2-4: Sua embed giu ID, khong tao ban trung ten ───────────────────────

def test_webx2_4_edit_embed_updates_same_row_and_keeps_id(client, temp_db):
    token = authed_client(client)
    headers = {"X-CSRF-Token": token}
    first = client.post(
        f"/api/guild/{GID}/embeds",
        json={"name": "Welcome", "embed": {"title": "Hi", "description": "old"}},
        headers=headers,
    )
    assert first.status_code == 200
    embed_id = first.get_json()["id"]

    second = client.post(
        f"/api/guild/{GID}/embeds",
        json={"id": embed_id, "name": "Welcome", "embed": {"title": "Hi", "description": "new"}},
        headers=headers,
    )
    assert second.status_code == 200
    body = second.get_json()
    assert body["ok"] is True and body["id"] == embed_id and body["updated"] is True

    rows = client.get(f"/api/guild/{GID}/embeds").get_json()
    assert len(rows) == 1, "sửa embed không được tạo thêm bản cùng tên"
    assert rows[0]["id"] == embed_id
    assert rows[0]["embed_data"]["description"] == "new"
    assert rows[0]["name"] == "Welcome"


def test_webx2_4_update_rejects_missing_or_foreign_embed_id(client, temp_db):
    import database as db

    other_guild_id = "888888888888888888"
    foreign_id = db.save_embed(other_guild_id, "Other", {"title": "Other"})
    token = authed_client(client)
    resp = client.post(
        f"/api/guild/{GID}/embeds",
        json={"id": foreign_id, "name": "Welcome", "embed": {"title": "Hijack"}},
        headers={"X-CSRF-Token": token},
    )
    assert resp.status_code == 404
    assert db.get_saved_embeds(other_guild_id)[0]["embed_data"]["title"] == "Other"
    assert db.get_saved_embeds(GID) == []


def test_webx2_4_editor_template_keeps_edit_id_and_offers_explicit_copy(client, temp_db):
    token = authed_client(client)
    client.post(
        f"/api/guild/{GID}/embeds",
        json={"name": "Welcome", "embed": {"description": "old"}},
        headers={"X-CSRF-Token": token},
    )
    html = client.get(f"/dashboard/{GID}/embeds").get_data(as_text=True)
    assert 'loadEmbedFromScript("embed-payload-1", "Welcome", 1)' in html
    assert "currentEditEmbedId" in html
    assert "saveEmbed(true)" in html, "nhân bản phải là hành động riêng"
    assert "if (editId) payload.id = editId;" in html


# ─── WEBX2-5: Trang dang nhap hien thi ly do OAuth that bai ──────────────────

def test_webx2_5_login_shows_translated_cancelled_reason(client, temp_db):
    with client.session_transaction() as s:
        s["ui_lang"] = "en"
    resp = client.get("/callback?error=access_denied", follow_redirects=True)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "You cancelled Discord sign-in. Please try again." in html
    assert "You cancelled Discord sign-in." in html


def test_webx2_5_login_shows_translated_expired_state(client, temp_db):
    with client.session_transaction() as s:
        s["ui_lang"] = "en"
    resp = client.get("/callback?state=wrong&code=abc", follow_redirects=True)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Your sign-in session is invalid or has expired. Please sign in again." in html


def test_webx2_5_oauth_exception_does_not_leak_raw_details(client, temp_db, monkeypatch):
    import dashboard.blueprints.public as pub

    monkeypatch.setattr(pub, "exchange_code", lambda code: (_ for _ in ()).throw(
        RuntimeError("SECRET-INTERNAL-DETAIL-42")
    ))
    client.get("/login")
    with client.session_transaction() as s:
        state = s["oauth_state"]
        s["ui_lang"] = "en"
    resp = client.get(f"/callback?state={state}&code=valid", follow_redirects=True)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Discord sign-in failed. Please try again later." in html
    assert "SECRET-INTERNAL-DETAIL-42" not in html
    assert "RuntimeError" not in html


def test_webx2_5_expired_dashboard_session_shows_translated_reason(client, temp_db):
    from dashboard.auth import drop_access_token
    from conftest import MOCK_GUILD_ID

    login(client)
    with client.session_transaction() as s:
        s["ui_lang"] = "en"
        token_id = s["oauth_token_id"]
    drop_access_token(token_id)
    resp = client.get(f"/dashboard/{MOCK_GUILD_ID}/welcome", follow_redirects=True)
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    # web_helpers._expire_session clear() toàn bộ session (kể cả ui_lang) rồi flash
    # câu tiếng Việt cố định; public.login thay bằng key đã dịch thay vì câu thô.
    assert "Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Vui lòng đăng nhập lại." in html
    assert "Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại." not in html
