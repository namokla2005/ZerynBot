"""Persistence ordering regressions, using only a per-test SQLite database."""
import asyncio
import threading

import database
from music import player as music_player


async def test_late_old_write_cannot_overwrite_new_state(temp_db, monkeypatch):
    old_started = threading.Event()
    release_old = threading.Event()
    old_finished = threading.Event()
    new_finished = threading.Event()
    original_upsert = database.upsert_guild

    def delayed_upsert(guild_id, **fields):
        is_old = fields['music_shuffle'] == 0
        if is_old:
            old_started.set()
            if not release_old.wait(5):
                raise TimeoutError('old write was not released')
        try:
            original_upsert(guild_id, **fields)
        finally:
            (old_finished if is_old else new_finished).set()

    monkeypatch.setattr(database, 'upsert_guild', delayed_upsert)
    music_player.persist_music_state('712345', loop_mode=1, autoplay=True, shuffle=False)
    try:
        assert await asyncio.to_thread(old_started.wait, 3)
        music_player.persist_music_state('712345', loop_mode=1, autoplay=True, shuffle=True)
        # The old implementation finishes the newer write while the old one is blocked.
        # A serial writer correctly cannot finish it until the old write is released.
        await asyncio.to_thread(new_finished.wait, 0.5)
    finally:
        release_old.set()
    assert await asyncio.to_thread(old_finished.wait, 3)
    assert await asyncio.to_thread(new_finished.wait, 3)
    with database._connect_sync() as conn:
        row = conn.execute(
            'SELECT music_loop_mode, music_autoplay, music_shuffle FROM guilds WHERE guild_id = ?',
            ('712345',),
        ).fetchone()
    assert tuple(row) == (1, 1, 1)


async def test_failed_write_logs_and_next_write_succeeds(temp_db, monkeypatch, caplog):
    original = database.upsert_guild
    finished = threading.Event()

    def flaky(guild_id, **fields):
        if not fields['music_shuffle']:
            raise RuntimeError('temporary database failure')
        original(guild_id, **fields)
        finished.set()

    monkeypatch.setattr(database, 'upsert_guild', flaky)
    music_player.persist_music_state('712350', shuffle=False)
    music_player.persist_music_state('712350', shuffle=True)
    assert await asyncio.to_thread(finished.wait, 3)
    assert 'persist_music_state failed' in caplog.text
    with database._connect_sync() as conn:
        assert conn.execute('SELECT music_shuffle FROM guilds WHERE guild_id=?', ('712350',)).fetchone()[0] == 1


async def test_other_guild_can_write_while_first_is_blocked(temp_db, monkeypatch):
    started, release, other_done, first_done = (threading.Event() for _ in range(4))
    original = database.upsert_guild

    def delayed(guild_id, **fields):
        if guild_id == '712348':
            started.set()
            assert release.wait(5)
        try:
            original(guild_id, **fields)
        finally:
            (first_done if guild_id == '712348' else other_done).set()

    monkeypatch.setattr(database, 'upsert_guild', delayed)
    music_player.persist_music_state('712348', shuffle=False)
    try:
        assert await asyncio.to_thread(started.wait, 3)
        music_player.persist_music_state('712349', shuffle=True)
        assert await asyncio.to_thread(other_done.wait, 3)
    finally:
        release.set()
    assert await asyncio.to_thread(first_done.wait, 3)
    with database._connect_sync() as conn:
        assert conn.execute('SELECT music_shuffle FROM guilds WHERE guild_id=?', ('712349',)).fetchone()[0] == 1


async def test_cancellation_during_old_write_preserves_latest(temp_db, monkeypatch):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = database.upsert_guild
    spawned = []
    original_spawn = music_player.taskbag.spawn

    def delayed(guild_id, **fields):
        if not fields['music_shuffle']:
            started.set()
            assert release.wait(5)
        original(guild_id, **fields)
        if fields['music_shuffle']:
            finished.set()

    def capture(coro, **kwargs):
        task = original_spawn(coro, **kwargs)
        spawned.append(task)
        return task

    monkeypatch.setattr(database, 'upsert_guild', delayed)
    monkeypatch.setattr(music_player.taskbag, 'spawn', capture)
    music_player.persist_music_state('712346', shuffle=False)
    try:
        assert await asyncio.to_thread(started.wait, 3)
        music_player.persist_music_state('712346', shuffle=True)
        spawned[0].cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 3)
    await asyncio.gather(*spawned, return_exceptions=True)
    with database._connect_sync() as conn:
        assert conn.execute('SELECT music_shuffle FROM guilds WHERE guild_id=?', ('712346',)).fetchone()[0] == 1


async def test_cancel_before_start_allows_later_update(temp_db, monkeypatch):
    spawned = []
    original_spawn = music_player.taskbag.spawn

    def capture(coro, **kwargs):
        task = original_spawn(coro, **kwargs)
        spawned.append(task)
        return task

    monkeypatch.setattr(music_player.taskbag, 'spawn', capture)
    music_player.persist_music_state('712347', shuffle=False)
    spawned[0].cancel()
    await asyncio.sleep(0)
    music_player.persist_music_state('712347', shuffle=True)
    await asyncio.sleep(0)
    await asyncio.gather(*spawned, return_exceptions=True)
    with database._connect_sync() as conn:
        assert conn.execute('SELECT music_shuffle FROM guilds WHERE guild_id=?', ('712347',)).fetchone()[0] == 1
