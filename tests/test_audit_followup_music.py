"""Regression tests for the follow-up Music audit (MUS-1..MUS-8)."""

import asyncio
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from discord.ext import commands

from cogs import music as m
from music import extractor as E
from music import player as P
from music import views


class Source:
    def __init__(self, *args, **kwargs):
        self.cleanup_calls = 0
        self._process = None

    def read(self):
        return b"audio"

    def cleanup(self):
        self.cleanup_calls += 1

    def is_opus(self):
        return True


class Voice:
    def __init__(self, playing=False, connected=True):
        self.connected = connected
        self.playing = playing
        self.paused = False
        self.source = None
        self.channel = object()
        self.played = []
        self.stop_calls = 0
        self.disconnect_calls = 0

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def play(self, source, after=None):
        self.source = source
        self.played.append((source, after))
        self.playing = True

    def stop(self):
        self.stop_calls += 1
        self.playing = False
        self.paused = False

    async def disconnect(self, force=False):
        self.disconnect_calls += 1
        self.connected = False


def make_track(title="A", ready=True, **extra):
    info = {"title": title, "webpage_url": f"https://example.com/{title}", "duration": 200}
    if ready:
        info.update(stream_url="https://cdn.example/audio", is_opus=True)
    info.update(extra)
    return P.Track(info)


async def wait_until(predicate, timeout=1.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return predicate()


@pytest.fixture
async def harness(monkeypatch):
    vc = Voice()
    cog = NS(_drop=lambda gid: None, _cancel_reconnect_task=lambda gid: None)
    guild = NS(id=42, voice_client=None, me=None)
    player = P.MusicPlayer(guild, None, vc, cog)
    monkeypatch.setattr(P.discord, "FFmpegOpusAudio", Source)
    monkeypatch.setattr(P.discord, "FFmpegPCMAudio", Source)
    monkeypatch.setattr(P.discord.opus, "is_loaded", lambda: True)
    import database

    stats = AsyncMock()
    monkeypatch.setattr(database, "async_increment_stat", stats)
    monkeypatch.setattr(P, "async_increment_stat", stats)
    monkeypatch.setattr(P, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    player._send_now_playing = AsyncMock()
    player._schedule_preload = lambda: None
    yield player, vc, stats
    player._cancel_stall_watchdog()
    player._reset_inactivity_timer()
    player._cancel_skip_guard()
    for task in (player._preload_task, player._end_drain):
        if task and not task.done():
            task.cancel()
    await asyncio.sleep(0)


def make_cog(player=None):
    cog = object.__new__(m.Music)
    cog._players = {}
    cog._player_locks = {}
    cog._connecting = set()
    cog._bg_tasks = set()
    cog._empty_voice_tasks = {}
    cog._reconnect_tasks = {}
    cog._grace_tasks = {}
    cog.bot = NS(user=NS(id=9), get_guild=lambda gid: NS(id=gid))
    if player is not None:
        cog._players[player.guild.id] = player
    return cog


# ─── MUS-1: module Music disabled ─────────────────────────────────────────────

async def test_mus1_play_command_blocked_when_music_disabled(monkeypatch):
    cog = make_cog()
    monkeypatch.setattr(m, "async_is_module_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(m, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    ctx = NS(guild=NS(id=1), command=NS(name="play", qualified_name="play"), send=AsyncMock())
    with pytest.raises(commands.CheckFailure, match="music_module_disabled"):
        await cog.cog_before_invoke(ctx)
    m.async_is_module_enabled.assert_awaited_once_with("1", "music")
    assert ctx.send.await_count == 1

    # stop remains usable to clean up an old session while module is disabled.
    stop_ctx = NS(guild=NS(id=1), command=NS(name="stop", qualified_name="stop"), send=AsyncMock())
    m.async_is_module_enabled.reset_mock()
    await cog.cog_before_invoke(stop_ctx)
    m.async_is_module_enabled.assert_not_awaited()
    stop_ctx.send.assert_not_awaited()


async def test_mus1_play_command_allowed_when_music_enabled(monkeypatch):
    cog = make_cog()
    monkeypatch.setattr(m, "async_is_module_enabled", AsyncMock(return_value=True))
    ctx = NS(guild=NS(id=1), command=NS(name="play", qualified_name="play"), send=AsyncMock())
    await cog.cog_before_invoke(ctx)
    ctx.send.assert_not_awaited()


async def test_mus1_search_selection_rechecks_module_after_extraction(monkeypatch):
    channel = object()
    player = NS(
        guild=NS(id=1),
        vc=NS(channel=channel, is_connected=lambda: True),
        _cleanup_done=False,
        _manual_stopped=False,
        _is_stopping=False,
        queue=[],
        add_and_play=AsyncMock(),
    )
    inter = NS(
        guild=player.guild,
        user=NS(id=10, mention="<@10>", voice=NS(channel=channel)),
        response=NS(defer=AsyncMock(), send_message=AsyncMock()),
        followup=NS(send=AsyncMock()),
        message=NS(edit=AsyncMock()),
    )
    results = [{"title": "Selected", "webpage_url": "https://example.test/song", "duration": 60}]
    view = views.SearchSelectView(results, inter.user, player, {"language": "en"})
    select = view.children[0]
    select._values = ["0"]
    monkeypatch.setattr(views, "async_is_module_enabled", AsyncMock(side_effect=[True, False]))
    monkeypatch.setattr(views, "extract_info", AsyncMock(return_value=results[0]))
    await select.callback(inter)
    assert views.async_is_module_enabled.await_count == 2
    player.add_and_play.assert_not_awaited()
    inter.followup.send.assert_awaited_once()


# ─── MUS-2: late autoplay result ─────────────────────────────────────────────

async def test_mus2_late_autoplay_result_does_not_replace_new_track(harness, monkeypatch):
    player, _, _ = harness
    a, b = make_track("A"), make_track("B")
    player.current, player.autoplay = a, True
    player._play = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def worker(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"title": "related", "webpage_url": "https://example.com/related"}

    monkeypatch.setattr(E, "run_extraction_job", worker)
    task = asyncio.create_task(player._handle_autoplay())
    await entered.wait()
    # User starts B while A's related search is still in flight.
    player.current = b
    player._play_seq += 1
    release.set()
    await task
    assert player.current is b
    player._play.assert_not_awaited()


@pytest.mark.parametrize("result", ["empty", "error"])
async def test_mus2_late_empty_or_error_result_is_discarded(harness, monkeypatch, result):
    player, _, _ = harness
    a, b = make_track("A"), make_track("B")
    player.current, player.autoplay = a, True
    player._on_queue_empty = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def worker(*args, **kwargs):
        entered.set()
        await release.wait()
        if result == "error":
            raise RuntimeError("late failure")
        return None

    monkeypatch.setattr(E, "run_extraction_job", worker)
    task = asyncio.create_task(player._handle_autoplay())
    await entered.wait()
    player.current = b
    player._play_seq += 1
    release.set()
    await task
    assert player.current is b
    player._on_queue_empty.assert_not_awaited()


async def test_mus2_autoplay_result_rechecked_under_play_lock(harness, monkeypatch):
    player, vc, _ = harness
    a, b = make_track("A"), make_track("B")
    player.current, player.autoplay = a, True
    await player._play_lock.acquire()
    monkeypatch.setattr(E, "run_extraction_job", AsyncMock(return_value={"title": "related", "webpage_url": "https://example.com/r"}))
    try:
        task = asyncio.create_task(player._handle_autoplay())
        await asyncio.sleep(0.02)  # task is now waiting on _play_lock inside _play
        player.current = b
        player._play_seq += 1
        player._play_lock.release()
        await task
    finally:
        if player._play_lock.locked():
            player._play_lock.release()
    assert player.current is b
    assert not vc.played


async def test_mus2_disabling_autoplay_during_search_empties_queue_once(harness, monkeypatch):
    player, _, _ = harness
    a = make_track("A")
    player.current, player.autoplay = a, True
    player._play = AsyncMock()
    player._on_queue_empty = AsyncMock()
    entered, release = asyncio.Event(), asyncio.Event()

    async def worker(*args, **kwargs):
        entered.set()
        await release.wait()
        return {"title": "related", "webpage_url": "https://example.com/related"}

    monkeypatch.setattr(E, "run_extraction_job", worker)
    task = asyncio.create_task(player._handle_autoplay())
    await entered.wait()
    player.autoplay = False  # user turned autoplay off while search in flight
    release.set()
    await task
    player._play.assert_not_awaited()
    player._on_queue_empty.assert_awaited_once()
    assert player.current is None


# ─── MUS-3: consecutive failures still advance finite queue ───────────────────

async def test_mus3_three_failed_tracks_still_dispatch_fourth(harness, monkeypatch):
    player, vc, _ = harness
    tracks = {name: make_track(name, ready=False) for name in ("A", "B", "C", "D")}
    player.queue = [tracks["A"], tracks["B"], tracks["C"], tracks["D"]]
    player.current = None
    player.autoplay = True
    empty_calls = []
    real_empty = player._on_queue_empty

    async def spy_empty():
        empty_calls.append(True)
        await real_empty()

    player._on_queue_empty = spy_empty

    async def fake_extract(query, force_refresh=False):
        if query.endswith("/D") or query == "D":
            return {"stream_url": "https://cdn.example/d", "is_opus": True}
        return None

    monkeypatch.setattr(P, "extract_info", fake_extract)
    await player._dispatch_next_async()
    assert await wait_until(lambda: player.current is tracks["D"], timeout=1.0), (
        "queue got stuck after three failures"
    )
    assert player.autoplay is False, "autoplay must be switched off at threshold"
    assert vc.played, "fourth valid track must play"
    assert not empty_calls, "_on_queue_empty must not run while finite queue remained"


async def test_mus3_empty_queue_after_failures_enables_auto_leave(harness, monkeypatch):
    player, _, _ = harness
    tracks = [make_track(name, ready=False) for name in ("A", "B", "C")]
    player.queue = tracks
    player.current = None
    empty_calls = []
    real_empty = player._on_queue_empty

    async def spy_empty():
        empty_calls.append(True)
        await real_empty()

    player._on_queue_empty = spy_empty
    monkeypatch.setattr(P, "extract_info", AsyncMock(return_value=None))
    await player._dispatch_next_async()
    assert await wait_until(lambda: empty_calls, timeout=1.0)
    await asyncio.sleep(0.05)
    assert len(empty_calls) == 1
    assert player.current is None
    assert player._inactivity_task is not None, "auto-leave counter must stay armed"


# ─── MUS-4: skip when source read is stuck ──────────────────────────────────

async def test_mus4_skip_times_out_stuck_source_and_advances_once(harness, monkeypatch):
    player, vc, _ = harness
    a, b = make_track("A"), make_track("B")
    player.current = a
    player.queue = [b]
    vc.playing = True
    stuck = Source()
    player._active_source = stuck
    monkeypatch.setattr(P, "SKIP_CALLBACK_TIMEOUT_SECONDS", 0.05)
    player.skip()
    assert player._skipped is True
    assert await wait_until(lambda: player.current is b, timeout=1.0), (
        "skip watchdog did not advance the queue"
    )
    assert stuck.cleanup_calls == 1, "stuck source must be cleaned with a bound"
    assert player._active_source is not stuck
    assert player._skipped is False
    await asyncio.sleep(0.1)
    assert len(vc.played) == 1, "next track must be dispatched exactly once"


# ─── MUS-5: first track added during reconnect ──────────────────────────────

async def test_mus5_track_added_during_reconnect_dispatches_once(harness, monkeypatch):
    player, old_vc, _ = harness
    old_vc.connected = False
    new_vc = Voice(connected=True)
    player.guild.voice_client = new_vc
    b = make_track("B")
    player.queue = [b]
    player.current = None
    player._is_reconnecting = True
    player._play = AsyncMock(return_value=True)
    real_sleep = asyncio.sleep

    async def quick_sleep(delay):
        await real_sleep(0)

    monkeypatch.setattr(P.asyncio, "sleep", quick_sleep)
    await player.resume_after_reconnect()
    assert player.vc is new_vc, "current voice client must be adopted before checking current"
    player._play.assert_awaited_once()
    assert player._play.await_args.args[0] is b
    assert player.queue == []
    assert player._is_reconnecting is False


# ─── MUS-6: playlist loader after /clearqueue ───────────────────────────────

def stored(n):
    return {
        "title": f"song {n}",
        "webpage_url": f"https://youtube.com/watch?v={n}",
        "duration": 120 + n,
        "thumbnail": f"https://images/{n}",
    }


async def test_mus6_playlist_loader_stops_after_clearqueue(harness, monkeypatch):
    import database

    player, vc, _ = harness
    vc.playing = True
    player.current = make_track("current")
    cog = make_cog(player)
    cog._ensure = AsyncMock(return_value=player)
    ctx = NS(
        guild=player.guild,
        author=NS(id=2, display_name="Tester", mention="<@2>"),
        interaction=None,
        command=NS(name="playlist"),
        defer=AsyncMock(),
        send=AsyncMock(return_value=NS(delete=AsyncMock(), edit=AsyncMock())),
    )
    tracks = [stored(i) for i in range(1, 5)]
    monkeypatch.setattr(m, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    monkeypatch.setattr(database, "async_get_playlist_by_name", AsyncMock(return_value={"tracks": tracks}))
    admitted = []
    original_add = player.add_and_play

    async def counted_add(track, *args, **kwargs):
        admitted.append(track.title)
        return await original_add(track, *args, **kwargs)

    player.add_and_play = counted_add
    real_sleep = asyncio.sleep
    sleep_entered, release_sleep = asyncio.Event(), asyncio.Event()

    async def fake_sleep(delay):
        if delay == 0.4:
            sleep_entered.set()
            await release_sleep.wait()
        else:
            await real_sleep(delay)

    monkeypatch.setattr(m.asyncio, "sleep", fake_sleep)
    await m.Music.playlist_play.callback(cog, ctx, name="saved")
    await asyncio.wait_for(sleep_entered.wait(), timeout=1.0)
    assert len(player.queue) == 3
    await m.Music.clearqueue_cmd.callback(cog, ctx)
    assert player.queue == []
    release_sleep.set()
    while cog._bg_tasks:
        await asyncio.gather(*list(cog._bg_tasks))
    await real_sleep(0.02)
    assert player.queue == [], "playlist loader added tracks after /clearqueue"
    assert admitted == ["song 1", "song 2", "song 3"]


async def test_mus6_stale_load_token_rejected_before_task_starts(harness):
    player, vc, _ = harness
    vc.playing = True
    player.current = make_track("current")
    cog = make_cog(player)
    token = player.begin_playlist_load()
    player.clear_queue()
    await cog._load_playlist_background(player, [stored(1), stored(2)], None, token)
    assert player.queue == []


# ─── MUS-7: duplicate playlist names ────────────────────────────────────────

def test_mus7_shared_name_normalization():
    from database.music import normalize_playlist_name

    assert normalize_playlist_name("Mix") == normalize_playlist_name(" mix ")
    assert normalize_playlist_name("  My   List ") == normalize_playlist_name("my list")


async def test_mus7_bot_rejects_case_variant_duplicate(temp_db, monkeypatch):
    import database as db

    db.create_playlist("999999999999999999", "Mix", "1", "Tester")
    monkeypatch.setattr(m, "async_get_guild_settings", AsyncMock(return_value={"language": "vi"}))
    ctx = NS(guild=NS(id=999999999999999999), author=NS(id=2, display_name="Tester"), send=AsyncMock())
    await m.Music.playlist_create.callback(None, ctx, name="mix")
    assert len(db.get_playlists("999999999999999999")) == 1
    ctx.send.assert_awaited_once_with(m.tr({"language": "vi"}, "music.pl_exists", name="mix"))


def test_mus7_dashboard_rejects_case_variant_duplicate(client, temp_db):
    from conftest import authed_client, MOCK_GUILD_ID
    import database as db

    token = authed_client(client)
    for name in ("Mix", "mix"):
        resp = client.post(
            f"/dashboard/{MOCK_GUILD_ID}/music/playlist/create",
            data={"playlist_name": name},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code in (200, 302)
    playlists = db.get_playlists(MOCK_GUILD_ID)
    assert len(playlists) == 1 and playlists[0]["name"] == "Mix"
    with client.session_transaction() as sess:
        flashes = sess.get("_flashes", [])
    assert any("trùng tên" in message for _, message in flashes), flashes


# ─── MUS-8: opus mode primary failure not recorded as success ───────────────

def test_mus8_opus_failure_not_noted_as_primary_success(monkeypatch):
    calls, notes = [], []
    E._reset_primary_health()
    monkeypatch.setattr(E, "_should_try_primary", lambda mode: True)
    monkeypatch.setattr(E, "_primary_available", lambda: True)
    monkeypatch.setattr(E, "_extract_sync", lambda query, mode: calls.append(mode))
    monkeypatch.setattr(E, "_note_primary_result", lambda ok: notes.append(ok))
    info, used = E._extract_policy_sync("query", "opus")
    assert info is None
    assert used == "primary"
    assert calls == ["primary"], "opus mode must never fall back to compat"
    assert notes == [False], "failed opus extraction must not be recorded as success"
    E._reset_primary_health()


def test_mus8_opus_valid_primary_still_recorded_success(monkeypatch):
    notes = []
    E._reset_primary_health()
    monkeypatch.setattr(E, "_should_try_primary", lambda mode: True)
    monkeypatch.setattr(E, "_primary_available", lambda: True)
    monkeypatch.setattr(E, "_extract_with_fallback", lambda q, mode: ({"title": "ok", "stream_url": "https://cdn/a"}, "primary"))
    monkeypatch.setattr(E, "_note_primary_result", lambda ok: notes.append(ok))
    info, used = E._extract_policy_sync("query", "opus")
    assert info and used == "primary"
    assert notes == [True]
    E._reset_primary_health()
