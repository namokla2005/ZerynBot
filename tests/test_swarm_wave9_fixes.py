"""Regression: empty guild refresh must clear session; pre-commit gate fails closed."""
import json

import dashboard.auth as dash_auth
from conftest import login


def test_dashboard_refresh_to_empty_guild_list_clears_session(client, temp_db, monkeypatch):
    login(client)
    with client.session_transaction() as sess:
        sess["guilds"] = [{"id": "1", "name": "Old Guild", "bot_in_guild": True}]
        sess["guilds_fetched_at"] = 0

    monkeypatch.setattr(dash_auth, "get_access_token", lambda: "tok")
    monkeypatch.setattr(dash_auth, "get_manageable_guilds", lambda token: [])

    resp = client.get("/dashboard")

    assert resp.status_code == 200
    with client.session_transaction() as sess:
        assert sess["guilds"] == []


def _run_gate(monkeypatch, payload):
    import scripts.dual_model_mcp as dm

    def fake_run(cmd, **kwargs):
        class R:
            returncode = 0
            stdout = ""

        if isinstance(cmd, list) and "diff" in cmd:
            R.stdout = "bot/cogs/x.py\n" if "--name-only" in cmd else "diff --git a/x b/x\n+print(1)\n"
        return R()

    monkeypatch.setattr(dm.subprocess, "run", fake_run)
    monkeypatch.setattr(dm, "_invoke_ai", lambda *a, **k: json.dumps(payload))
    monkeypatch.setattr(dm, "_project_baseline", lambda: "baseline")
    text = dm.execute_pre_commit_check()
    return dm._last_pre_commit_verdict, text


def test_gate_missing_verdict_fails_closed(monkeypatch):
    verdict, text = _run_gate(monkeypatch, {"risk_level": "LOW", "summary": "looks fine"})
    assert verdict == "FIX_REQUIRED"
    assert "CẦN KHẮC PHỤC" in text


def test_gate_unknown_verdict_fails_closed(monkeypatch):
    verdict, _ = _run_gate(monkeypatch, {"risk_level": "LOW", "verdict": "MAYBE", "summary": "?"})
    assert verdict == "FIX_REQUIRED"


def test_gate_negative_or_substring_verdicts_fail_closed(monkeypatch):
    for value in ("NOT_READY", "ALREADY_REVIEWED", "NOT READY TO COMMIT"):
        verdict, _ = _run_gate(monkeypatch, {"risk_level": "LOW", "verdict": value, "summary": "?"})
        assert verdict == "FIX_REQUIRED", value


def test_gate_unknown_risk_level_is_high(monkeypatch):
    verdict, text = _run_gate(
        monkeypatch, {"risk_level": "WEIRD", "verdict": "READY_TO_COMMIT", "summary": "ok"}
    )
    assert verdict == "READY_TO_COMMIT"
    assert "🔴 CAO (HIGH)" in text


def test_gate_risk_substring_values_are_not_low(monkeypatch):
    for value in ("FOLLOW", "NOT_LOW", "LOW but dangerous", "không thấp", "high risk"):
        _, text = _run_gate(
            monkeypatch, {"risk_level": value, "verdict": "READY_TO_COMMIT", "summary": "ok"}
        )
        assert "🔴 CAO (HIGH)" in text, value


def test_gate_vietnamese_medium_risk_is_recognised(monkeypatch):
    _, text = _run_gate(
        monkeypatch, {"risk_level": "trung bình", "verdict": "READY_TO_COMMIT", "summary": "ok"}
    )
    assert "🟡 TRUNG BÌNH (MEDIUM)" in text


def test_gate_ready_verdict_passes(monkeypatch):
    verdict, text = _run_gate(
        monkeypatch, {"risk_level": "LOW", "verdict": "READY_TO_COMMIT", "summary": "ok"}
    )
    assert verdict == "READY_TO_COMMIT"
    assert "SẴN SÀNG COMMIT" in text
