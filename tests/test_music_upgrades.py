"""Regression tests for the 8 music upgrades (history/prev, queue select, seek,
24/7 inactivity, instant opus-copy volume, embed debounce, state persistence,
favorites + progress auto-refresh)."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import discord

import database
import music.cog_voice as cv
import music.player as P
import music.views as views
import cogs.music as music_cog


class Source:
    def __init__(self, *args, **kwargs):
        self.cleanup_calls = 0
        self._process = None

    def read(self, *args):
        return b"audio"

    def cleanup(self):
        self.cleanup_calls += 1

    def is_opus(self):
        return True


class Voice:
    def __init__(self, channel=object()):
        self.connected = True
        self.playing = False
        self.paused = False
        self.source = None
        self.channel = channel
        self.played = []
        self.stop_calls = 0
        self.disconnect_calls = 0
        self.pause_calls = 0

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
        self.paused = False

    def stop(self):
        self.stop_calls += 1
        self.playing = False
        self.paused = False

    def pause(self):
        self.paused = True
        self.playing = False
        self.pause_calls += 1

    def resume(self):
        self.paused = False
        self.playing = True

    async def disconnect(self, force=False):
        self.disconnect_calls += 1
        self.connected = False


class Guild:
    id = 42
    voice_client = None
    me = None

    async def change_voice_state(self, channel=None, self_deaf=False):
        pass


class Cog:
    def __init__(self):
        self.dropped = []

    def _drop(self, gid):
        self.dropped.append(gid)

    def _cancel_reconnect_task(self, gid):
        pass


def make_track(title="A", duration=200, url=None, **extra):
    info = {
        "title": title,
        "webpage_url": url or f"https://example.com/{title}",
        "duration": duration,
    }
    info.update(stream_url="https://cdn.example/audio", is_opus=True)
    info.update(extra)
    return P.Track(info)


@pytest.fixture
async def real_player(monkeypatch):
    vc = Voice()
    cog = Cog()
    guild = Guild()
    player = P.MusicPlayer(guild, None, vc, cog=cog)
    monkeypatch.setattr(P.discord, "FFmpegOpusAudio", Source)
    monkeypatch.setattr(P.discord, "FFmpegPCMAudio", Source)
    monkeypatch.setattr(P.discord.opus, "is_loaded", lambda: True)
    stats = AsyncMock()
    monkeypatch.setattr(database, "async_increment_stat", stats)
    monkeypatch.setattr(P, "async_increment_stat", stats)
    monkeypatch.setattr(P, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    player._send_now_playing = AsyncMock()
    player._schedule_preload = lambda: None
    yield player, vc
    player._cancel_stall_watchdog()
    player._cancel_progress_refresh()
    player._reset_inactivity_timer()
    player._cancel_skip_guard()
    for task in (player._preload_task, player._end_drain,
                 player._volume_reapply_task, player._embed_update_task,
                 player._progress_task):
        if task and not task.done():
            task.cancel()
    await asyncio.sleep(0)


# ─── 1. History & prev button ───────────────────────────────────────────────

async def test_history_records_previous_track_only_on_real_track_change(real_player):
    player, vc = real_player
    a, b, c = make_track("A"), make_track("B"), make_track("C")
    await player._play(a)
    assert player.history == []
    await player._play(b)
    assert player.history == [a]
    # seek/replay/recovery on the same track must not push it
    await player._play(b, seek_offset=10)
    assert player.history == [a]
    player.loop_mode = 1
    vc.playing = False
    await player._handle_after_play_async(None, 200, b)
    await asyncio.sleep(0)
    assert player.current is b and player.history == [a]
    player.loop_mode = 0
    await player._play(c)
    assert player.history == [a, b]


async def test_history_caps_at_twenty_and_pop_skips_current_and_suppresses(real_player):
    player, vc = real_player
    for i in range(25):
        player._push_history(make_track(f"T{i}"))
    assert len(player.history) == 20
    assert player.history[0].title == "T5"
    current = make_track("current")
    player.current = current
    player.history.append(current)
    previous = make_track("prev")
    player.history.append(previous)
    popped = player.pop_history()
    assert popped is previous
    assert player._suppress_history_push is True
    # next real track change does not push the old current back into history
    player.current = previous
    nxt = make_track("next")
    await player._play(nxt)
    assert previous not in player.history


def test_prev_button_uses_history_or_reports_no_history():
    async def scenario():
        player = FakePlayer(1)
        cog = attach(player)
        shell = views.MusicControlView(cog=cog)
        player.pop_history = Mock(return_value=None)
        inter = interaction(player)
        await shell.btn_prev.callback(inter)
        assert inter.followup.send.await_args.kwargs.get("ephemeral") is True
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.no_history")

        previous = make_track("previous")
        player.pop_history = Mock(return_value=previous)
        inter2 = interaction(player)
        await shell.btn_prev.callback(inter2)
        assert player.queue[0] is previous
        assert player.skips == 1
    asyncio.run(scenario())


# ─── 2. Queue select "play next" ────────────────────────────────────────────

def test_queue_select_moves_chosen_track_to_front_preserving_list():
    async def scenario():
        player = FakePlayer(1)
        attach(player)
        tracks = [make_track(f"T{i}") for i in range(30)]
        player.queue.extend(tracks)
        queue_ref = player.queue
        shell = views.MusicControlView(cog=player.cog)

        inter = interaction(player)
        await shell.btn_queue.callback(inter)
        kwargs = inter.response.messages[-1][1]
        assert kwargs.get("ephemeral") is True
        view = kwargs.get("view")
        assert isinstance(view, views.QueueSelectView)
        select = next(c for c in view.children if isinstance(c, views.QueueSelect))
        assert len(select.options) == 25

        select._values = ["4"]
        inter2 = interaction(player)
        await select.callback(inter2)
        assert player.queue is queue_ref, "queue list identity must be preserved"
        assert player.queue[0] is tracks[4]
        assert len(player.queue) == 30
        assert inter2.response.edited is not None
        assert inter2.followup.send.await_args.kwargs.get("ephemeral") is True
        assert tracks[4].title in inter2.followup.send.await_args.args[0]
    asyncio.run(scenario())


# ─── 3. Seek ±10 buttons ────────────────────────────────────────────────────

def test_seek_buttons_apply_clamped_relative_seek_and_keep_pause():
    async def scenario():
        player = FakePlayer(1)
        attach(player)
        shell = views.MusicControlView(cog=player.cog)
        track = make_track("song", duration=100)
        player.current = track
        player.elapsed = 50
        player._play = AsyncMock(return_value=True)

        inter = interaction(player)
        await shell.btn_seek_forward.callback(inter)
        assert player._play.await_args.args[0] is track
        assert player._play.await_args.kwargs["seek_offset"] == 60
        assert tr_seek_ok(inter) == views.tr({"language": "en"}, "music.seek_ok", time="01:00")

        inter_back = interaction(player)
        await shell.btn_seek_back.callback(inter_back)
        assert player._play.await_args.kwargs["seek_offset"] == 40

        # clamp to 0
        player.elapsed = 0
        inter_low = interaction(player)
        await shell.btn_seek_back.callback(inter_low)
        assert player._play.await_args.kwargs["seek_offset"] == 0

        # clamp to duration - 1
        player.elapsed = 100
        inter_high = interaction(player)
        await shell.btn_seek_forward.callback(inter_high)
        assert player._play.await_args.kwargs["seek_offset"] == 99

        # paused state restored after seek
        player.elapsed = 30
        player.vc.paused = True
        player.vc.playing = False

        async def play_and_resume(track_arg, seek_offset=0):
            player.vc.paused = False
            player.vc.playing = True
            return True

        player._play = AsyncMock(side_effect=play_and_resume)
        inter_pause = interaction(player)
        await shell.btn_seek_forward.callback(inter_pause)
        assert player.vc.paused is True
        assert player.pause_start > 0
        assert player.vc.pause_calls == 1
    asyncio.run(scenario())


def tr_seek_ok(interaction_obj):
    return interaction_obj.followup.send.await_args.args[0]


def test_seek_buttons_reject_missing_live_or_bad_duration():
    async def scenario():
        player = FakePlayer(1)
        attach(player)
        shell = views.MusicControlView(cog=player.cog)
        player._play = AsyncMock(return_value=True)

        player.current = None
        inter = interaction(player)
        await shell.btn_seek_forward.callback(inter)
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.no_song_playing")
        player._play.assert_not_awaited()

        player.current = make_track("live", duration=0)
        inter = interaction(player)
        await shell.btn_seek_back.callback(inter)
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.seek_live_err")
        player._play.assert_not_awaited()

        player.current = make_track("live2", duration=100, is_live=True)
        inter = interaction(player)
        await shell.btn_seek_forward.callback(inter)
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.seek_live_err")
        player._play.assert_not_awaited()
    asyncio.run(scenario())


# ─── 4. 24/7 mode + inactivity timeout ──────────────────────────────────────

class FakeClock:
    def __init__(self, step):
        self.step = step
        self.now = 1000.0

    def monotonic(self):
        self.now += self.step
        return self.now

    def time(self):
        return self.now


async def test_inactivity_timeout_helpers_clamp_and_fallback(monkeypatch):
    monkeypatch.setattr(P, "INACTIVITY_TIMEOUT", 180)
    assert P.MusicPlayer._inactivity_timeout_from({"music_inactivity_timeout": 10}) == 30
    assert P.MusicPlayer._inactivity_timeout_from({"music_inactivity_timeout": 99999}) == 3600
    assert P.MusicPlayer._inactivity_timeout_from({"music_inactivity_timeout": 120}) == 120
    assert P.MusicPlayer._inactivity_timeout_from({"music_inactivity_timeout": 0}) == 180
    assert P.MusicPlayer._inactivity_timeout_from({"music_inactivity_timeout": "bad"}) == 180
    assert P.MusicPlayer._inactivity_timeout_from({}) == 180
    assert P.MusicPlayer._mode_247_enabled({"music_mode_247": 1}) is True
    assert P.MusicPlayer._mode_247_enabled({}) is False


async def test_inactivity_countdown_skips_when_247_enabled(real_player, monkeypatch):
    player, vc = real_player
    player.stop = AsyncMock()
    monkeypatch.setattr(P, "async_get_guild_settings", AsyncMock(return_value={"music_mode_247": 1}))
    monkeypatch.setattr(P, "time", FakeClock(step=9999))
    await player._inactivity_countdown()
    player.stop.assert_not_awaited()


async def test_inactivity_countdown_rereads_247_each_heartbeat(real_player, monkeypatch):
    player, vc = real_player
    player.stop = AsyncMock()
    settings = AsyncMock(side_effect=[
        {"music_inactivity_timeout": 300},
        {"music_mode_247": 1},
    ])
    monkeypatch.setattr(P, "async_get_guild_settings", settings)
    monkeypatch.setattr(P, "time", FakeClock(step=20))
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        return None

    monkeypatch.setattr(P.asyncio, "sleep", fake_sleep)
    await player._inactivity_countdown()
    assert settings.await_count >= 2
    player.stop.assert_not_awaited()
    await real_sleep(0)


async def test_inactivity_countdown_leaves_after_timeout(real_player, monkeypatch):
    player, vc = real_player
    player.text_channel = None
    player.stop = AsyncMock()
    monkeypatch.setattr(P, "async_get_guild_settings", AsyncMock(return_value={"music_inactivity_timeout": 30}))
    monkeypatch.setattr(P, "time", FakeClock(step=9999))
    await player._inactivity_countdown()
    player.stop.assert_awaited_once()


# ─── 5. Instant volume for opus-copy ────────────────────────────────────────

async def test_volume_reapply_restarts_opus_copy_at_current_position(real_player, monkeypatch):
    player, vc = real_player
    monkeypatch.setattr(P, "VOLUME_REAPPLY_DEBOUNCE_SECONDS", 0.01)
    track = make_track("opus", duration=200)
    player.current = track
    player.start_time = time.time() - 50
    vc.playing = True
    vc.source = Source()
    player._using_opus_copy = True
    player.volume = 1.0
    player._play = AsyncMock(return_value=True)

    player.set_volume(0.5)
    task = player._volume_reapply_task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), timeout=1)
    player._play.assert_awaited_once()
    assert player._play.await_args.args[0] is track
    assert 48 <= player._play.await_args.kwargs["seek_offset"] <= 52


async def test_volume_reapply_coalesces_rapid_changes_and_skips_ineligible(real_player, monkeypatch):
    player, vc = real_player
    monkeypatch.setattr(P, "VOLUME_REAPPLY_DEBOUNCE_SECONDS", 0.03)
    track = make_track("opus", duration=200)
    player.current = track
    player.start_time = time.time() - 20
    vc.playing = True
    vc.source = Source()
    player._using_opus_copy = True
    seen = []

    async def record(track_arg, seek_offset=0):
        seen.append((track_arg, seek_offset, player.volume))
        return True

    player._play = record
    player.set_volume(0.4)
    player.set_volume(0.6)
    player.set_volume(0.8)
    task = player._volume_reapply_task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), timeout=1)
    assert len(seen) == 1 and seen[0][2] == 0.8

    # live stream is not restarted
    live = make_track("live", duration=0, is_live=True)
    player.current = live
    player.start_time = time.time() - 5
    player._play = AsyncMock(return_value=True)
    assert await player._reapply_volume_now() is False
    player._play.assert_not_awaited()

    # near the end of a track: do not restart
    ending = make_track("ending", duration=100)
    player.current = ending
    player.start_time = time.time() - 99
    assert await player._reapply_volume_now() is False
    player._play.assert_not_awaited()

    # PCMVolumeTransformer branch updates immediately without restart
    pcm = P.discord.PCMVolumeTransformer(P.discord.AudioSource(), volume=1.0)
    player.current = make_track("pcm", duration=200)
    player.start_time = time.time() - 20
    vc.source = pcm
    player._using_opus_copy = False
    player._play = AsyncMock(return_value=True)
    player.set_volume(0.3)
    assert pcm.volume == 0.3
    await asyncio.sleep(0.05)
    player._play.assert_not_awaited()


async def test_volume_reapply_preserves_pause(real_player, monkeypatch):
    player, vc = real_player
    track = make_track("paused", duration=200)
    player.current = track
    player.start_time = time.time() - 30
    vc.playing = False
    vc.paused = True
    vc.source = Source()
    player._using_opus_copy = True
    player.volume = 0.7

    async def replay(track_arg, seek_offset=0):
        vc.paused = False
        vc.playing = True
        return True

    player._play = AsyncMock(side_effect=replay)
    assert await player._reapply_volume_now() is True
    assert vc.paused is True
    assert player.pause_start > 0


# ─── 6. Debounced Now Playing embed refresh ─────────────────────────────────

async def test_set_volume_debounces_embed_edit_to_one_call(real_player, monkeypatch):
    player, vc = real_player
    monkeypatch.setattr(P, "EMBED_UPDATE_DEBOUNCE_SECONDS", 0.02)
    player.current = make_track("debounce", duration=120)
    player.now_playing_msg = SimpleNamespace(edit=AsyncMock())
    player._using_opus_copy = False
    vc.playing = False
    vc.source = None

    player.set_volume(0.5, refresh=True)
    player.set_volume(0.6, refresh=True)
    player.set_volume(0.7, refresh=True)
    task = player._embed_update_task
    assert task is not None
    await asyncio.wait_for(asyncio.shield(task), timeout=1)
    player.now_playing_msg.edit.assert_awaited_once()
    embed = player.now_playing_msg.edit.await_args.kwargs["embed"]
    assert "70%" in embed.description


async def test_set_volume_refresh_false_and_custom_message_param(real_player, monkeypatch):
    player, vc = real_player
    monkeypatch.setattr(P, "EMBED_UPDATE_DEBOUNCE_SECONDS", 0.02)
    player.current = make_track("norefresh", duration=120)
    player.now_playing_msg = SimpleNamespace(edit=AsyncMock())
    player._using_opus_copy = False
    vc.playing = False
    player.set_volume(0.5, refresh=False)
    await asyncio.sleep(0.05)
    player.now_playing_msg.edit.assert_not_awaited()

    custom = SimpleNamespace(edit=AsyncMock())
    player.now_playing_msg.edit.reset_mock()
    await player.update_now_playing(message=custom)
    custom.edit.assert_awaited_once()
    player.now_playing_msg.edit.assert_not_awaited()


# ─── 7. Persist loop/autoplay/shuffle across restart ────────────────────────

async def test_ensure_loads_saved_music_state(monkeypatch):
    class FakeVoice:
        def __init__(self, client, channel):
            self.client, self.channel = client, channel
            self.connected = True

        def is_connected(self):
            return True

        def is_playing(self):
            return False

        def is_paused(self):
            return False

    class FakeVoiceChannel:
        id = 555

        async def connect(self, self_deaf=False, cls=None):
            vc = cls(self.guild_bot, self)
            self.guild_bot.voice_client = vc
            return vc

    class FakeMember:
        def __init__(self, room):
            self.voice = SimpleNamespace(channel=room)

    class FakeGuild:
        id = 42
        me = SimpleNamespace(voice=None)

        def __init__(self, room):
            self.voice_client = None
            self._room = room

        async def change_voice_state(self, channel=None, self_deaf=False):
            pass

    room = FakeVoiceChannel()
    guild = FakeGuild(room)
    room.guild_bot = guild
    cog = object.__new__(music_cog.Music)
    cog.bot = SimpleNamespace(loop=asyncio.get_running_loop(), get_cog=lambda name: cog)
    cog._unloading = False
    cog._join_tasks = set()
    cog._players = {}
    cog._player_locks = {}
    cog._registry_lock = asyncio.Lock()
    cog._connecting = set()
    cog._bg_tasks = set()
    cog._empty_voice_tasks = {}
    cog._reconnect_tasks = {}
    cog._grace_tasks = {}
    monkeypatch.setattr(cv.discord, "VoiceClient", FakeVoice)
    monkeypatch.setattr(cv, "async_get_guild_settings", AsyncMock(return_value={
        "language": "en", "music_loop_mode": 2, "music_autoplay": 1, "music_shuffle": 1,
    }))
    ctx = SimpleNamespace(
        guild=guild, author=FakeMember(room), channel=object(),
        send=AsyncMock(),
    )
    player = await cog._ensure(ctx)
    assert player is not None
    assert player.loop_mode == 2
    assert player.autoplay is True
    assert player.shuffle_mode is True
    # stop/cleanup: avoid leaking timers or voice connections
    player._manual_stopped = True
    player._cancel_progress_refresh()
    player._reset_inactivity_timer()
    cog._players.clear()


async def test_loop_autoplay_shuffle_buttons_persist_state(monkeypatch):
    written = []

    def fake_upsert(guild_id, **fields):
        written.append((guild_id, fields))

    monkeypatch.setattr(database, "upsert_guild", fake_upsert)
    monkeypatch.setattr(views, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    monkeypatch.setattr(database, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))

    async def scenario():
        player = FakePlayer(1)
        attach(player)
        shell = views.MusicControlView(cog=player.cog)
        await shell.btn_loop.callback(interaction(player))
        await shell.btn_autoplay.callback(interaction(player))
        await shell.btn_shuffle.callback(interaction(player))
        for _ in range(50):
            if len(written) >= 3:
                break
            await asyncio.sleep(0.02)
        return player

    player = await scenario()
    assert len(written) >= 3
    last = written[-1]
    assert last[0] == "1"
    assert last[1] == {"music_loop_mode": 1, "music_autoplay": 1, "music_shuffle": 1}
    assert player.loop_mode == 1 and player.autoplay is True and player.shuffle_mode is True


async def test_cog_loop_and_autoplay_commands_persist_state(monkeypatch):
    written = []

    def fake_upsert(guild_id, **fields):
        written.append((guild_id, fields))

    monkeypatch.setattr(database, "upsert_guild", fake_upsert)
    monkeypatch.setattr(music_cog, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))

    player = FakePlayer(2)
    cog = object.__new__(music_cog.Music)
    cog._players = {2: player}
    ctx = SimpleNamespace(guild=SimpleNamespace(id=2), send=AsyncMock())

    await music_cog.Music.loop.callback(cog, ctx)
    for _ in range(50):
        if written:
            break
        await asyncio.sleep(0.02)
    assert written[-1][0] == "2" and written[-1][1]["music_loop_mode"] == 1

    await music_cog.Music.autoplay_cmd.callback(cog, ctx)
    for _ in range(50):
        if len(written) >= 2:
            break
        await asyncio.sleep(0.02)
    assert written[-1][1]["music_autoplay"] == 1


async def test_stop_does_not_persist_reset_state(real_player, monkeypatch):
    player, vc = real_player
    written = []
    monkeypatch.setattr(database, "upsert_guild", lambda gid, **kw: written.append(kw))
    player.loop_mode = 2
    player.autoplay = True
    await player.stop()
    await asyncio.sleep(0.05)
    assert written == []


# ─── 8. Favorites + auto-refreshing progress ────────────────────────────────

def test_favorite_button_no_playlists_or_error(monkeypatch):
    async def scenario():
        player = FakePlayer(1)
        attach(player)
        shell = views.MusicControlView(cog=player.cog)

        monkeypatch.setattr(views, "async_get_playlists", AsyncMock(return_value=[]))
        inter = interaction(player)
        await shell.btn_favorite.callback(inter)
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.no_playlists")
        assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

        monkeypatch.setattr(views, "async_get_playlists", AsyncMock(side_effect=RuntimeError("db locked")))
        inter2 = interaction(player)
        await shell.btn_favorite.callback(inter2)
        assert inter2.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.favorite_error")
    asyncio.run(scenario())


def test_favorite_button_saves_track_to_selected_playlist(monkeypatch):
    async def scenario():
        player = FakePlayer(1)
        attach(player)
        shell = views.MusicControlView(cog=player.cog)
        track = make_track("fav", duration=90, url="https://youtu.be/fav")
        track.uploader = "Uploader"
        track.thumbnail = "https://img/x.jpg"
        player.current = track
        playlists = [{"id": 7, "name": "Mix", "creator_id": "10"}]
        monkeypatch.setattr(views, "async_get_playlists", AsyncMock(return_value=playlists))
        saved = AsyncMock(return_value=1)
        monkeypatch.setattr(views, "async_add_track_to_playlist", saved)

        inter = interaction(player)
        await shell.btn_favorite.callback(inter)
        kwargs = inter.followup.send.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "en"}, "music.favorite_title")
        view = kwargs["view"]
        select = next(c for c in view.children if isinstance(c, views.FavoritePlaylistSelect))
        assert len(select.options) == 1

        select._values = ["0"]
        inter2 = interaction(player)
        await select.callback(inter2)
        args = saved.await_args.args
        assert args[0] == 7 and args[2] == "1"
        assert args[1] == {
            "title": "fav",
            "url": "https://youtu.be/fav",
            "duration": 90,
            "webpage_url": "https://youtu.be/fav",
            "thumbnail": "https://img/x.jpg",
            "uploader": "Uploader",
        }
        assert "Mix" in inter2.response.edited["content"]

        # friendly error when DB write fails
        saved.side_effect = RuntimeError("db locked")
        saved.reset_mock()
        view2 = views.FavoritePlaylistView(playlists, track, 1, {"language": "en"})
        select2 = next(c for c in view2.children if isinstance(c, views.FavoritePlaylistSelect))
        select2._values = ["0"]
        inter3 = interaction(player)
        await select2.callback(inter3)
        assert inter3.response.messages[-1][0][0] == views.tr({"language": "en"}, "music.favorite_error")
    asyncio.run(scenario())


async def test_progress_refresh_single_task_updates_only_while_playing(real_player, monkeypatch):
    player, vc = real_player
    monkeypatch.setattr(P, "PROGRESS_REFRESH_SECONDS", 0.02)
    player.current = make_track("progress", duration=200)
    player.update_now_playing = AsyncMock()
    vc.playing = True
    player._start_progress_refresh()
    first = player._progress_task
    assert first is not None
    player._start_progress_refresh()
    assert player._progress_task is first, "only one progress refresh task per player"
    await asyncio.sleep(0.07)
    assert player.update_now_playing.await_count >= 1
    calls = player.update_now_playing.await_count
    vc.paused = True
    vc.playing = False
    await asyncio.sleep(0.07)
    assert player.update_now_playing.await_count == calls, "paused playback must not refresh"
    player._cancel_progress_refresh()
    assert player._progress_task is None


async def test_stop_cancels_progress_refresh_task(real_player):
    player, vc = real_player
    player.current = make_track("stop", duration=200)
    player.update_now_playing = AsyncMock()
    vc.playing = True
    player._start_progress_refresh()
    task = player._progress_task
    assert task is not None
    await player.stop()
    assert player._progress_task is None
    await asyncio.sleep(0)
    assert task.done()


# ─── Shared fakes for view tests ────────────────────────────────────────────

class Resp:
    def __init__(self):
        self.messages = []
        self.deferred = False
        self.edited = None
        self.edit_message_calls = 0

    async def defer(self, **kwargs):
        self.deferred = True

    async def send_message(self, *args, **kwargs):
        self.messages.append((args, kwargs))

    async def edit_message(self, **kwargs):
        self.edit_message_calls += 1
        self.edited = kwargs
        self.messages.append(((kwargs.get("content"),), kwargs))


def interaction(player, user=None):
    if user is None:
        user = SimpleNamespace(
            id=10, mention="<@10>", display_name="Tester",
            voice=SimpleNamespace(channel=player.vc.channel),
        )
    return SimpleNamespace(
        guild=player.guild, guild_id=player.guild.id, user=user,
        response=Resp(), followup=SimpleNamespace(send=AsyncMock()),
        message=SimpleNamespace(edit=AsyncMock()),
        channel=getattr(player, "text_channel", None),
    )


def attach(player):
    registry = {player.guild.id: player}
    cog = SimpleNamespace(_get=registry.get)
    player.cog = cog
    return cog


class FakePlayer:
    def __init__(self, gid):
        self.guild = SimpleNamespace(id=gid)
        self.vc = Voice()
        self.cog = None
        self.autoplay = False
        self.loop_mode = 0
        self.shuffle_mode = False
        self.volume = 1.0
        self.pause_start = 0.0
        self.total_paused_time = 0.0
        self.now_playing_msg = None
        self.current = make_track(f"Guild {gid}", duration=60)
        self.queue = []
        self.text_channel = SimpleNamespace(send=AsyncMock())
        self._cleanup_done = False
        self._manual_stopped = False
        self._is_stopping = False
        self._using_opus_copy = False
        self._active_source = None
        self.elapsed = 0
        self.skips = 0
        self.volume_calls = []
        self.toggle_calls = 0

    def get_elapsed(self):
        return self.elapsed

    def set_volume(self, volume, refresh=True):
        self.volume_calls.append((volume, refresh))
        self.volume = max(0.01, min(1.5, volume))

    def toggle_shuffle(self):
        self.toggle_calls += 1
        self.shuffle_mode = not self.shuffle_mode
        return self.shuffle_mode

    def skip(self):
        self.skips += 1

    def remove_track_at(self, position):
        if position < 1 or position > len(self.queue):
            return None
        return self.queue.pop(position - 1)


@pytest.fixture(autouse=True)
def offline_view_settings(monkeypatch):
    monkeypatch.setattr(views, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
    monkeypatch.setattr(database, "async_get_guild_settings", AsyncMock(return_value={"language": "en"}))
