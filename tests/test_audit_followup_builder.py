"""Regression tests for audit follow-up fixes in Server Builder/deploy (OPS-1..8, COREX1-2)."""
import asyncio
import copy
import json
import os
from collections import defaultdict, deque
from types import SimpleNamespace as NS

import pytest

from test_server_builder import FakeChannel, FakeGuild, _import_engine, _new_cog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    return open(os.path.join(ROOT, rel), encoding="utf-8").read()


def test_ops8_ci_checks_each_shell_script_separately(tmp_path):
    src = _read(".github/workflows/ci.yml")
    step_start = src.index("Kiểm tra cú pháp shell")
    run_start = src.index("run: |", step_start)
    run_block = src[run_start:src.index("\n\n", run_start)]
    commands = [
        line.strip()
        for line in run_block.splitlines()
        if line.strip().startswith("bash -n ")
    ]
    assert commands == ["bash -n scripts/watchdog.sh", "bash -n scripts/termux_boot.sh"]

    import subprocess

    good = tmp_path / "good.sh"
    bad = tmp_path / "bad.sh"
    good.write_text("echo ok\n", encoding="utf-8")
    bad.write_text("if then\n", encoding="utf-8")
    assert subprocess.run(["bash", "-n", str(good)]).returncode == 0
    assert subprocess.run(["bash", "-n", str(bad)]).returncode != 0


def test_corex1_2_startup_recovery_retries_and_gates_claims(monkeypatch):
    sb_mod = _new_cog(FakeGuild())[0]
    calls = {"recover": 0, "claim": 0}

    async def flaky_recover():
        calls["recover"] += 1
        if calls["recover"] < 3:
            raise RuntimeError("temporary sqlite lock")
        return 1

    async def fake_claim():
        calls["claim"] += 1
        return None

    async def fake_sleep(delay):
        sleeps.append(delay)

    sleeps = []
    monkeypatch.setattr(sb_mod, "async_fail_stale_server_builder_jobs", flaky_recover)
    monkeypatch.setattr(sb_mod, "async_claim_next_server_builder_job", fake_claim)
    monkeypatch.setattr(sb_mod.asyncio, "sleep", fake_sleep)

    async def ready():
        return None

    cog = sb_mod.ServerBuilder.__new__(sb_mod.ServerBuilder)
    cog.bot = NS(wait_until_ready=ready)
    cog._stale_recovered = False
    cog._guild_locks = defaultdict(asyncio.Lock)

    # Worker must not claim anything before recovery succeeds.
    asyncio.run(cog.worker_loop())
    assert calls["claim"] == 0

    asyncio.run(cog.before_worker_loop())
    assert cog._stale_recovered is True
    assert calls["recover"] == 3
    assert sleeps == [2.0, 4.0]

    # Calling on_ready afterwards must not rescan jobs that were just accepted.
    asyncio.run(cog.on_ready())
    assert calls["recover"] == 3

    asyncio.run(cog.worker_loop())
    assert calls["claim"] == 1


def test_ops1_deletion_preview_changed_returns_409(client, temp_db, monkeypatch):
    from conftest import MOCK_GUILD_ID, authed_client
    from dashboard.blueprints import server_builder as bp

    actor = {
        "is_owner": True,
        "administrator": True,
        "manage_channels": True,
        "manage_roles": True,
        "manage_guild": True,
        "bitfield": "8",
        "member_role_ids": [],
        "user_top_role_pos": 100,
    }

    def live_structure(extra_channel=False):
        channels = [
            {"id": "3001", "name": "INFO", "type": 4, "position": 0, "overwrite": [], "overwrites": []},
            {"id": "3002", "name": "keep-me", "type": 0, "parent_id": "3001", "position": 0, "overwrites": []},
            {"id": "3003", "name": "delete-me", "type": 0, "parent_id": "3001", "position": 1, "overwrites": []},
        ]
        if extra_channel:
            channels.append({
                "id": "3004", "name": "created-later", "type": 0,
                "parent_id": "3001", "position": 2, "overwrites": [],
            })
        return {
            "channels": channels,
            "roles": [{"id": MOCK_GUILD_ID, "name": "@everyone", "position": 0, "permissions": "0"}],
            "bot_permissions": {"administrator": True, "manage_channels": True, "manage_roles": True, "bitfield": "8"},
            "bot_top_role_pos": 50,
            "bot_in_guild": True,
            "guild_features": ["COMMUNITY"],
            "bitrate_limit": 96000,
        }

    monkeypatch.setattr(bp, "get_actor_guild_authority", lambda *a, **k: dict(actor))
    monkeypatch.setattr(bp, "get_guild_live_structure", lambda gid, *a, **k: live_structure())

    token = authed_client(client)
    headers = {"X-CSRF-Token": token}
    target_tree = {
        "roles": [],
        "categories": [{
            "id": "3001", "name": "INFO", "position": 0, "overwrites": [],
            "channels": [{
                "id": "3002", "temp_id": "live_3002", "name": "renamed", "type": 0,
                "parent_id": "3001", "position": 0, "overwrites": [],
            }],
        }],
        "uncategorized": [],
    }
    base = f"/api/guild/{MOCK_GUILD_ID}/server-builder"
    preview = client.post(
        f"{base}/preview-diff",
        json={"tree": target_tree, "safe_mode": False, "confirm_deletions": False},
        headers=headers,
    )
    assert preview.status_code == 200, preview.get_data(as_text=True)
    preview_data = preview.get_json()
    assert preview_data["deletion_review"]["has_deletions"] is True
    reviewed = preview_data["deletion_review"]["targets"]
    assert reviewed == [{"kind": "channel", "id": "3003"}]

    # Another admin creates channel B between preview and apply -> deletion set changes.
    monkeypatch.setattr(bp, "get_guild_live_structure", lambda gid, *a, **k: live_structure(extra_channel=True))
    apply_body = {
        "tree": target_tree,
        "safe_mode": False,
        "confirm_deletions": True,
        "reviewed_deletions": reviewed,
    }
    conflicted = client.post(f"{base}/apply", json=apply_body, headers=headers)
    assert conflicted.status_code == 409, conflicted.get_data(as_text=True)
    assert conflicted.get_json()["error"] == "deletion_preview_changed"
    ids = {item["id"] for item in conflicted.get_json()["delete_targets"]}
    assert ids == {"3003", "3004"}


def test_ops2_worker_only_writes_explicit_binding_delta(temp_db):
    import database as db

    guild = FakeGuild(owner_id=111)
    channel = FakeChannel(2001, "old-name", 0, guild)
    guild.channels.append(channel)
    gid = str(guild.id)
    db.upsert_guild(gid, autoroles_user=json.dumps(["8000"]), autoroles_enabled=0)
    db.upsert_automod_settings(gid, log_channel_id="9001")
    db.set_logger_settings(gid, {"log_channel_id": "9002"})

    sbe = _import_engine()
    live = {
        "roles": [],
        "categories": [],
        "uncategorized": [{
            "id": "2001", "name": "old-name", "type": 0, "position": 0,
            "topic": "", "slowmode": 0, "nsfw": False, "overwrites": [],
            "sync_permissions": True, "bind_module": None,
        }],
        "bindings": {
            "welcome": "9001",
            "autoroles_user": "8000",
            "bot_logs": "9001",
        },
    }
    target = copy.deepcopy(live)
    target["uncategorized"][0]["name"] = "new-name"
    diff = sbe.compute_diff(live, target, safe_mode=True)
    assert diff["binding_changes"] == {}
    assert [op["op"] for op in diff["operations"]] == ["update_channel"]

    plan = {
        "operations": diff["operations"],
        "summary": diff["summary"],
        "bindings": target["bindings"],
        "binding_changes": diff["binding_changes"],
    }
    job = db.create_server_builder_job(
        gid, "111", plan,
        {"safe_mode": True, "confirm_deletions": False, "auto_bind_modules": True, "send_guides": False},
        1, 1.0,
    )
    _, cog = _new_cog(guild)
    asyncio.run(cog._execute_job(asyncio.run(db.async_claim_next_server_builder_job())))
    assert db.get_server_builder_job(job["id"])["status"] == "completed"
    assert channel.name == "new-name"
    assert db.get_guild_settings(gid)["autoroles_enabled"] == 0
    assert db.get_logger_settings(gid)["log_channel_id"] == "9002"
    assert db.get_automod_settings(gid)["log_channel_id"] == "9001"


def test_ops7_rollback_stops_on_git_check_error_and_reports_result(monkeypatch):
    import scripts.termux_deploy as deploy

    prev = "a" * 40

    class ErrExecutor:
        def __init__(self):
            self.commands = []

        def exec(self, cmd, timeout=30.0):
            self.commands.append(cmd)
            return "", "fatal: index.lock", 128

    ex = ErrExecutor()
    result = deploy._rollback_remote(ex, {"bot_dir": "~/ZerynBot"}, prev)
    assert result["ok"] is False
    assert "Kiểm tra trạng thái Git lỗi" in result["reason"]
    assert len(ex.commands) == 1
    assert all("git reset" not in cmd for cmd in ex.commands)

    # Refuses to operate outside the ZerynBot repo.
    outside = ErrExecutor()
    res_outside = deploy._rollback_remote(outside, {"bot_dir": "~/OtherRepo"}, prev)
    assert res_outside["ok"] is False
    assert outside.commands == []

    # Success path re-verifies SHA and readiness through the existing executor helpers.
    class OkExecutor:
        def __init__(self):
            self.commands = []

        def exec(self, cmd, timeout=30.0):
            self.commands.append(cmd)
            if "git status" in cmd:
                return "", "", 0
            if "git reset --hard" in cmd:
                return "HEAD is now at " + prev[:8], "", 0
            if "git rev-parse HEAD" in cmd:
                return prev, "", 0
            if "main.py --restart" in cmd:
                return "restarted", "", 0
            return "", "", 0

    ex2 = OkExecutor()
    monkeypatch.setattr(
        deploy, "_wait_deploy_ready",
        lambda executor, cfg, **kw: ("Bot:       RUNNING\nDashboard: RUNNING", '{"online": true}'),
    )
    result_ok = deploy._rollback_remote(ex2, {"bot_dir": "~/ZerynBot"}, prev)
    assert result_ok["ok"] is True
    assert result_ok["sha"] == prev
    assert result_ok["ready"] is True
    assert any("git rev-parse HEAD" in cmd for cmd in ex2.commands)


def test_ops3_js_counts_pending_deletions_and_keeps_confirmation():
    src = _read("dashboard/static/js/server_builder.js")
    assert "function deleteCountFromSummary" in src
    assert "summary.has_deletions && !summary.confirm_deletions" in src
    assert "Math.max(direct, targets)" in src
    assert "els.confirmDeletions.checked = false" in src
    assert "const confirmDeletions = Boolean(summary.has_deletions && els.confirmDeletions.checked)" in src

    import shutil
    import subprocess

    node = shutil.which("node")
    if node:
        start = src.index("function deleteCountFromSummary")
        end = src.index("function summaryDeleteTargets", start)
        snippet = src[start:end] + """
const a = deleteCountFromSummary({ has_deletions: true, delete_targets: [{kind:'channel', id:'1'}] });
const b = deleteCountFromSummary({ has_deletions: false, safe_mode: true, delete_targets: [{kind:'channel', id:'1'}] });
const c = deleteCountFromSummary({ has_deletions: true, delete_roles: 1, delete_channels: 1, delete_targets:[{kind:'role',id:'1'},{kind:'channel',id:'2'}] });
if (a !== 1 || b !== 0 || c !== 2) throw new Error(JSON.stringify([a,b,c]));
"""
        proc = subprocess.run([node, "-e", snippet], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr or proc.stdout


def test_ops4_explicit_channel_unbind_writes_null_and_preset_omission_keeps_binding(temp_db):
    import database as db

    sbe = _import_engine()
    live = {
        "roles": [],
        "categories": [],
        "uncategorized": [{
            "id": "2001", "name": "welcome", "type": 0, "position": 0,
            "topic": "", "slowmode": 0, "nsfw": False, "overwrites": [],
            "sync_permissions": True, "bind_module": None,
        }],
        "bindings": {"welcome": "2001", "verify": "2001", "bot_logs": "2001"},
    }
    # A preset/tree that simply omits bindings (channel bind_module null) must not unbind.
    elided = {"roles": [], "categories": [], "uncategorized": [copy.deepcopy(live["uncategorized"][0])]}
    elided["uncategorized"][0]["name"] = "welcome-renamed"
    diff_elided = sbe.compute_diff(live, elided, safe_mode=True)
    assert diff_elided["binding_changes"] == {}
    assert not [op for op in diff_elided["operations"] if op["op"] == "bind_modules"]

    # Explicit channel_unbinds list is distinct and clears exactly that module.
    target = copy.deepcopy(elided)
    target["channel_unbinds"] = ["welcome"]
    diff_unbind = sbe.compute_diff(live, target, safe_mode=True)
    assert diff_unbind["binding_changes"] == {"welcome": None}

    guild = FakeGuild(owner_id=111)
    guild.channels.append(FakeChannel(2001, "welcome-renamed", 0, guild))
    gid = str(guild.id)
    db.upsert_guild(gid, welcome_channel_id="2001")
    db.upsert_verify_settings(gid, channel_id="2001")
    plan = {
        "operations": diff_unbind["operations"],
        "summary": diff_unbind["summary"],
        "bindings": target.get("bindings", {}),
        "binding_changes": diff_unbind["binding_changes"],
    }
    job = db.create_server_builder_job(
        gid, "111", plan,
        {"safe_mode": True, "confirm_deletions": False, "auto_bind_modules": True, "send_guides": False},
        len(diff_unbind["operations"]), 1.0,
    )
    _, cog = _new_cog(guild)
    asyncio.run(cog._execute_job(asyncio.run(db.async_claim_next_server_builder_job())))
    done = db.get_server_builder_job(job["id"])
    assert done["status"] == "completed", done
    assert db.get_guild_settings(gid)["welcome_channel_id"] is None
    assert db.get_verify_settings(gid)["channel_id"] == "2001"
    assert not any("read-back still shows" in e.get("message", "") for e in done["step_logs"])


def test_ops5_tickets_option_hidden_until_save_contract_exists():
    html = _read("dashboard/templates/server_builder.html")
    assert '<option value="tickets">' not in html
    assert 'value="welcome"' in html and 'value="verify"' in html and 'value="bot_logs"' in html


def test_ops6_deferred_name_topic_records_fields_retry_and_partial_result(temp_db):
    import time
    import database as db

    guild = FakeGuild(owner_id=111)
    guild.channels.append(FakeChannel(2001, "n0", 0, guild))
    _, cog = _new_cog(guild)
    plan = {
        "operations": [
            {"op": "update_channel", "channel_id": "2001", "old_name": "n0", "new_name": "name-1",
             "changes": {"name": "name-1"}, "cost_seconds": 1.0, "label": "Rename 1"},
            {"op": "update_channel", "channel_id": "2001", "old_name": "name-1", "new_name": "name-2",
             "changes": {"name": "name-2"}, "cost_seconds": 1.0, "label": "Rename 2"},
            {"op": "update_channel", "channel_id": "2001", "old_name": "name-2", "new_name": "name-3",
             "changes": {"name": "name-3", "topic": "deferred-topic", "slowmode": 10},
             "cost_seconds": 1.0, "label": "Rename 3"},
        ]
    }
    now = time.time()
    job = db.create_server_builder_job(
        str(guild.id), "111", plan, {"auto_bind_modules": False, "send_guides": False}, 3, 3.0
    )
    asyncio.run(cog._execute_job(asyncio.run(db.async_claim_next_server_builder_job())))
    done = db.get_server_builder_job(job["id"])
    assert done["status"] == "completed"
    deferred = [e for e in done["step_logs"] if e.get("code") == "channel_edit_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["fields"] == {"name": "name-3", "topic": "deferred-topic"}
    assert deferred[0]["retry_at"] >= now
    # Existing user-facing warning tokens stay intact.
    assert all(token in deferred[0]["message"] for token in ("Skipped/deferred", "without retry", "2-in-10m", "2-edits-per-10m"))
    partial = [e for e in done["step_logs"] if e.get("code") == "partial_result"]
    assert len(partial) == 1
    assert partial[0]["skipped"][0]["fields"] == {"name": "name-3", "topic": "deferred-topic"}

    js = _read("dashboard/static/js/server_builder.js")
    assert "jobHasPartialResult" in js
    assert "keep the draft" in js
    html = _read("dashboard/templates/server_builder.html")
    assert "partial_job_notice" in html and "deletion_preview_changed" in html
