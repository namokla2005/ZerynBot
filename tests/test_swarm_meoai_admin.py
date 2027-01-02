"""Focused coverage for the meoai.top admin integration."""
from pathlib import Path

import pytest

from conftest import login, set_csrf_token


@pytest.fixture()
def owner_client(client, temp_db, monkeypatch):
    import config

    monkeypatch.setattr(config, "BOT_OWNER_ID", 111111111111111111)
    login(client)
    return client


def test_admin_saves_meoai_pool_and_accepts_provider(owner_client, temp_db):
    import database as db

    key = "meoai_test_key_1234567890"
    token = set_csrf_token(owner_client)
    response = owner_client.post(
        "/admin/ai_key",
        data={
            "meoai_api_keys": key,
            "global_ai_provider": "meoai",
            "global_ai_model": "deepseek/deepseek-v4.1-flash-1214",
            "global_ai_model_provider": "meoai",
        },
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code in (200, 302)
    assert db.get_global_setting("meoai_api_keys", "") == key
    assert db.get_global_setting("global_ai_provider") == "meoai"


def test_admin_rejects_unknown_model_provider(owner_client):
    token = set_csrf_token(owner_client)
    response = owner_client.post(
        "/admin/ai_key",
        data={"global_ai_model_provider": "not-a-provider", "global_ai_model": "model-x"},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 400


def test_test_ai_key_passes_meoai_payload_to_pool_test(owner_client, temp_db, monkeypatch):
    import ai_manager

    captured = {}

    def fake_test_all_pools(gemini, groq, openrouter, *, target_model=None, meoai_keys=None):
        captured.update(gemini=gemini, groq=groq, openrouter=openrouter,
                        meoai=meoai_keys, target_model=target_model)
        return []

    monkeypatch.setattr(ai_manager.ai_manager, "test_all_pools", fake_test_all_pools)
    token = set_csrf_token(owner_client)
    response = owner_client.post(
        "/api/admin/test_ai_key",
        json={"gemini_keys": "", "groq_keys": "", "openrouter_keys": "",
              "meoai_keys": "payload-meoai-key", "model": "test-model"},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 200
    assert captured["meoai"] == ["payload-meoai-key"]
    assert captured["target_model"] == "test-model"


def test_test_ai_key_falls_back_to_saved_meoai_pool(owner_client, temp_db, monkeypatch):
    import ai_manager
    import database as db

    db.set_global_setting("meoai_api_keys", "saved-meoai-key")
    captured = {}

    def fake_test_all_pools(gemini, groq, openrouter, *, target_model=None, meoai_keys=None):
        captured["meoai"] = meoai_keys
        return []

    monkeypatch.setattr(ai_manager.ai_manager, "test_all_pools", fake_test_all_pools)
    token = set_csrf_token(owner_client)
    response = owner_client.post(
        "/api/admin/test_ai_key",
        json={"gemini_keys": "", "groq_keys": "", "openrouter_keys": "", "meoai_keys": ""},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 200
    assert captured["meoai"] == ["saved-meoai-key"]


def test_admin_template_contains_meoai_controls():
    template = Path(__file__).parents[1] / "dashboard" / "templates" / "admin.html"
    content = template.read_text(encoding="utf-8")
    assert 'name="meoai_api_keys"' in content
    assert 'id="meoaiKeysInput"' in content
    assert 'value="meoai"' in content
    assert "['meoai', 'Mèo AI (meoai.top)']" in content
