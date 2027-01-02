"""Regression: quoted deploy dir, module toggle bool parsing, ai_logger db retry."""
from pathlib import Path

from conftest import MOCK_GUILD_ID, authed_client

ROOT = Path(__file__).resolve().parent.parent


def test_deploy_commands_quote_bot_dir():
    import scripts.termux_deploy as td

    src = (ROOT / "scripts/termux_deploy.py").read_text(encoding="utf-8")
    assert "cd {cfg['bot_dir']}" not in src
    assert "du -sh {cfg['bot_dir']}/data" not in src
    assert "cd -- {_quoted_bot_dir(cfg)} &&" in src
    assert td._quoted_bot_dir({"bot_dir": "~/ZerynBot"}) == '"$HOME"/ZerynBot'
    assert td._quoted_bot_dir({"bot_dir": "/home/u/my bot'x"}) == "'/home/u/my bot'\"'\"'x'"


def test_toggle_module_string_false_means_disabled(client, temp_db):
    token = authed_client(client)
    hdr = {"X-CSRF-Token": token}

    r = client.post(f"/api/guild/{MOCK_GUILD_ID}/modules/music", json={"enabled": "false"}, headers=hdr)
    assert r.status_code == 200
    assert r.get_json()["enabled"] is False

    r2 = client.post(f"/api/guild/{MOCK_GUILD_ID}/modules/music", json={"enabled": "true"}, headers=hdr)
    assert r2.status_code == 200
    assert r2.get_json()["enabled"] is True


def test_ai_logger_rechecks_db_import_in_worker():
    src = (ROOT / "ai_logger.py").read_text(encoding="utf-8")
    assert "if db is None:" in src
    assert "db = self._get_db()" in src
