"""Regression: /backup must zip a SQLite snapshot, not the live bot.db file."""
import asyncio
import io
import os
import threading
import time
import zipfile
from types import SimpleNamespace

import cogs.admin as admin_mod


class DummyCtx:
    def __init__(self, uid=42):
        self.author = SimpleNamespace(id=uid)
        self.guild = None
        self.sent = []

    async def defer(self, *args, **kwargs):
        return None

    async def send(self, *args, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(edit=None)


def _patch_common(monkeypatch, fake_snapshot, dests):
    async def fake_checkpoint():
        return "ok"

    async def fake_settings(guild_id):
        return {}

    monkeypatch.setattr(admin_mod, "snapshot_database", fake_snapshot)
    monkeypatch.setattr(admin_mod, "async_wal_checkpoint", fake_checkpoint)
    monkeypatch.setattr(admin_mod, "async_get_guild_settings", fake_settings)
    monkeypatch.setattr(admin_mod.config, "BOT_OWNER_ID", 42, raising=False)
    monkeypatch.setattr(os.path, "isfile", lambda path: True)


def test_backup_command_zips_snapshot_and_removes_temp_file(monkeypatch):
    snapshot_bytes = b"SQLite format 3\x00SNAPSHOT-ONLY"
    dests = []

    def fake_snapshot(dest):
        dests.append(dest)
        with open(dest, "wb") as fh:
            fh.write(snapshot_bytes)
        return len(snapshot_bytes)

    _patch_common(monkeypatch, fake_snapshot, dests)

    cog = object.__new__(admin_mod.Admin)
    ctx = DummyCtx(uid=42)
    asyncio.run(admin_mod.Admin.backup_cmd.callback(cog, ctx))

    assert dests, "snapshot_database was not used"
    assert ".snapshot_manual_" in os.path.basename(dests[0])
    assert not os.path.exists(dests[0]), "temporary snapshot was not removed"

    file_obj = next(kw["file"] for kw in ctx.sent if "file" in kw)
    with zipfile.ZipFile(io.BytesIO(file_obj.fp.getvalue())) as zf:
        assert zf.read("bot.db") == snapshot_bytes


def test_two_backups_get_distinct_snapshot_paths(monkeypatch):
    dests = []

    def fake_snapshot(dest):
        dests.append(dest)
        with open(dest, "wb") as fh:
            fh.write(b"SQLite format 3\x00" + str(len(dests)).encode())
        return 25

    _patch_common(monkeypatch, fake_snapshot, dests)

    cog = object.__new__(admin_mod.Admin)
    asyncio.run(admin_mod.Admin.backup_cmd.callback(cog, DummyCtx(uid=42)))
    asyncio.run(admin_mod.Admin.backup_cmd.callback(cog, DummyCtx(uid=42)))

    assert len(dests) == 2
    assert dests[0] != dests[1], "concurrent /backup calls must not share a snapshot path"
    assert all(not os.path.exists(d) for d in dests)


def test_cancelled_backup_lets_worker_finish_and_cleans_snapshot(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    dests = []

    def slow_snapshot(dest):
        dests.append(dest)
        with open(dest, "wb") as fh:
            fh.write(b"SQLite format 3\x00partial")
        started.set()
        release.wait(5)
        with open(dest, "ab") as fh:
            fh.write(b"\x00done")
        return 29

    _patch_common(monkeypatch, slow_snapshot, dests)

    cog = object.__new__(admin_mod.Admin)

    async def scenario():
        task = asyncio.create_task(admin_mod.Admin.backup_cmd.callback(cog, DummyCtx(uid=42)))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # The worker thread still owns the snapshot: it must NOT be deleted early.
        assert os.path.exists(dests[0]), "snapshot was deleted while the worker was still writing"
        release.set()
        deadline = time.monotonic() + 5
        while os.path.exists(dests[0]) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert not os.path.exists(dests[0]), "worker thread did not clean up its snapshot"
