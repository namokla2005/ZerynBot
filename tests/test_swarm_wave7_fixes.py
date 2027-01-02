"""Regression: a failed OAuth callback must not leave a half-logged-in session."""


def test_failed_callback_does_not_leave_user_in_session(client, temp_db, monkeypatch):
    import dashboard.blueprints.public as public

    monkeypatch.setattr(public, "exchange_code", lambda code: {"access_token": "***"})
    monkeypatch.setattr(public, "get_user", lambda token: {"id": "1", "username": "u"})
    monkeypatch.setattr(public, "get_manageable_guilds", lambda token: [])

    def boom(user):
        raise RuntimeError("avatar lookup failed")

    monkeypatch.setattr(public, "get_avatar_url", boom)

    with client.session_transaction() as sess:
        sess["oauth_state"] = "state-123"

    resp = client.get("/callback?code=abc&state=state-123")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

    with client.session_transaction() as sess:
        assert "user" not in sess
