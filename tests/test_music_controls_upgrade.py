"""Regression tests for Now Playing control upgrades: volume, shuffle, lyrics, queue."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import database
import music.views as views
from music.embeds import _make_np_embed
from music.player import MusicPlayer, Track


class Response:
    def __init__(self):
        self.messages = []
        self.deferred = []

    async def defer(self, **kwargs):
        self.deferred.append(kwargs)

    async def send_message(self, *args, **kwargs):
        self.messages.append((args, kwargs))


class Voice:
    def __init__(self, channel):
        self.channel = channel
        self.paused = False
        self.connected = True
        self.source = None

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return not self.paused

    def is_paused(self):
        return self.paused

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False


class Player:
    def __init__(self, gid, channel):
        self.guild = SimpleNamespace(id=gid)
        self.vc = Voice(channel)
        self.cog = None
        self.autoplay = False
        self.loop_mode = 0
        self.shuffle_mode = False
        self.volume = 1.0
        self.pause_start = 0.0
        self.total_paused_time = 0.0
        self.current = Track({"title": f"Guild {gid}", "duration": 60, "webpage_url": "https://youtu.be/x"})
        self.queue = [
            Track({"title": "Second", "duration": 30, "webpage_url": "https://youtu.be/y"}),
            Track({"title": "Third", "duration": 40, "webpage_url": "https://youtu.be/z"}),
        ]
        self.text_channel = SimpleNamespace(send=AsyncMock())
        self._cleanup_done = False
        self._manual_stopped = False
        self._is_stopping = False
        self._active_source = None
        self._using_opus_copy = False
        self.volume_calls = []
        self.toggle_calls = 0

    def get_elapsed(self):
        return 0

    def set_volume(self, volume, refresh=True):
        self.volume_calls.append((volume, refresh))
        self.volume = max(0.01, min(1.5, volume))

    def toggle_shuffle(self):
        self.toggle_calls += 1
        self.shuffle_mode = not self.shuffle_mode
        return self.shuffle_mode


def interaction(player, user=None):
    if user is None:
        user = SimpleNamespace(id=10, mention="<@10>", display_name="Tester",
                               voice=SimpleNamespace(channel=player.vc.channel))
    return SimpleNamespace(
        guild=player.guild, guild_id=player.guild.id, user=user,
        response=Response(), followup=SimpleNamespace(send=AsyncMock()),
        message=SimpleNamespace(edit=AsyncMock()), channel=player.text_channel,
    )


def attach(*players):
    registry = {p.guild.id: p for p in players}
    cog = SimpleNamespace(_get=registry.get)
    for p in players:
        p.cog = cog
    return cog


@pytest.fixture(autouse=True)
def offline_settings(monkeypatch):
    monkeypatch.setattr(views, "async_get_guild_settings", AsyncMock(side_effect=lambda gid: {"language": "vi"}))
    monkeypatch.setattr(database, "async_get_guild_settings", AsyncMock(return_value={"language": "vi"}))


def test_persistent_shell_has_stable_button_ids_and_rows():
    shell = views.MusicControlView(cog=SimpleNamespace(_get=lambda gid: None))
    ids = {c.custom_id for c in shell.children}
    assert ids == {
        "music_skip", "music_stop", "music_pause", "music_loop", "music_autoplay",
        "music_vol_down", "music_vol_up", "music_shuffle", "music_lyrics", "music_queue",
        "music_prev", "music_seek_back", "music_seek_forward", "music_favorite",
    }
    rows = {}
    for child in shell.children:
        rows.setdefault(child.row, []).append(child.custom_id)
    assert all(len(items) <= 5 for items in rows.values())
    assert rows == {
        0: ["music_autoplay", "music_prev", "music_pause", "music_skip", "music_stop"],
        1: ["music_loop", "music_shuffle", "music_queue", "music_vol_down", "music_vol_up"],
        2: ["music_lyrics", "music_seek_back", "music_seek_forward", "music_favorite"],
    }


def test_volume_buttons_step_ten_percent_and_clamp():
    async def scenario():
        player = Player(1, object())
        attach(player)
        shell = views.MusicControlView(cog=player.cog)

        up = interaction(player)
        await shell.btn_vol_up.callback(up)
        assert player.volume_calls[-1] == (pytest.approx(1.1), True)
        assert up.response.deferred
        # Volume now relies on player.set_volume(refresh=True) debounced update
        # (no separate immediate _edit_control edit).
        assert up.message.edit.await_count == 0

        player.volume = 1.5
        down = interaction(player)
        await shell.btn_vol_up.callback(down)
        assert player.volume == 1.5
        assert len(player.volume_calls) == 1

        player.volume = 0.05
        low = interaction(player)
        await shell.btn_vol_down.callback(low)
        assert player.volume_calls[-1] == (pytest.approx(0.01), True)

    asyncio.run(scenario())


def test_shuffle_button_toggles_mode_refreshes_embed_and_confirms():
    async def scenario():
        player = Player(1, object())
        attach(player)
        shell = views.MusicControlView(cog=player.cog)
        inter = interaction(player)
        await shell.btn_shuffle.callback(inter)
        assert player.shuffle_mode is True
        assert player.toggle_calls == 1
        rendered = inter.message.edit.await_args.kwargs["view"]
        assert rendered.btn_shuffle.style is not None
        embed = inter.message.edit.await_args.kwargs["embed"]
        assert "Trộn bài" in embed.description
        inter.followup.send.assert_awaited()
        text = inter.followup.send.await_args.args[0]
        assert "bật trộn bài" in text.lower()
        assert inter.followup.send.await_args.kwargs.get("ephemeral") is True

        again = interaction(player)
        await shell.btn_shuffle.callback(again)
        assert player.shuffle_mode is False
        assert "tắt trộn bài" in again.followup.send.await_args.args[0].lower()

    asyncio.run(scenario())


def test_shuffle_enqueue_inserts_randomly_only_when_enabled(monkeypatch):
    player = SimpleNamespace(queue=[], shuffle_mode=False)
    t1, t2, t3 = object(), object(), object()
    MusicPlayer._enqueue(player, t1)
    MusicPlayer._enqueue(player, t2)
    assert player.queue == [t1, t2]

    player.shuffle_mode = True
    player.queue = [object(), object()]
    monkeypatch.setattr("music.player.random.randint", lambda a, b: b)
    MusicPlayer._enqueue(player, t3)
    assert player.queue[-1] is t3

    calls = []
    monkeypatch.setattr("music.player.random.shuffle", lambda q: calls.append(len(q)))
    real_shuffle = MusicPlayer.toggle_shuffle
    dummy = SimpleNamespace(queue=[1, 2, 3], shuffle_mode=False)
    assert real_shuffle(dummy) is True
    assert calls == [3]
    assert real_shuffle(dummy) is False


def test_lyrics_button_single_page_multipage_and_not_found(monkeypatch):
    async def scenario():
        player = Player(1, object())
        attach(player)
        shell = views.MusicControlView(cog=player.cog)

        async def single(query):
            return ("line one\nline two", "Artist - Song")

        monkeypatch.setattr(views, "_fetch_lyrics_from_lrclib", single)
        inter = interaction(player)
        await shell.btn_lyrics.callback(inter)
        assert inter.response.deferred[-1] == {"ephemeral": True, "thinking": True}
        kwargs = inter.followup.send.await_args.kwargs
        assert kwargs.get("ephemeral") is True
        assert "Artist - Song" in kwargs["embed"].title
        assert kwargs["embed"].description == "line one\nline two"

        async def multi(query):
            return ("\n".join(f"line {i}" for i in range(300)), "Artist - Long")

        monkeypatch.setattr(views, "_fetch_lyrics_from_lrclib", multi)
        inter2 = interaction(player)
        await shell.btn_lyrics.callback(inter2)
        kwargs2 = inter2.followup.send.await_args.kwargs
        assert isinstance(kwargs2["view"], views.LyricsPaginatorView)
        assert len(kwargs2["view"].pages) > 1
        assert kwargs2["wait"] is True

        async def missing(query):
            return (None, None)

        monkeypatch.setattr(views, "_fetch_lyrics_from_lrclib", missing)
        inter3 = interaction(player)
        await shell.btn_lyrics.callback(inter3)
        msg = inter3.followup.send.await_args.args[0]
        assert "Guild 1" in msg
        assert inter3.followup.send.await_args.kwargs.get("ephemeral") is True

    asyncio.run(scenario())


def test_queue_button_and_empty_state():
    async def scenario():
        player = Player(1, object())
        attach(player)
        shell = views.MusicControlView(cog=player.cog)
        inter = interaction(player)
        await shell.btn_queue.callback(inter)
        embed = inter.response.messages[-1][1]["embed"]
        assert "Guild 1" in embed.description
        assert "Second" in embed.description and "Third" in embed.description
        assert inter.response.messages[-1][1].get("ephemeral") is True

        player.current = None
        player.queue = []
        inter2 = interaction(player)
        await shell.btn_queue.callback(inter2)
        embed2 = inter2.response.messages[-1][1]["embed"]
        assert "Hết" in embed2.description or "hết" in embed2.description

    asyncio.run(scenario())


def test_np_embed_shows_shuffle_indicator_only_when_enabled():
    track = Track({"title": "Song", "duration": 120, "webpage_url": "https://youtu.be/x"})
    off = _make_np_embed(track, [], 0, 1.0, 10, {"language": "vi"})
    on = _make_np_embed(track, [], 0, 1.0, 10, {"language": "vi"}, shuffle_mode=True)
    assert "Trộn bài" not in off.description
    assert "Trộn bài" in on.description


def test_player_set_volume_refresh_flag(monkeypatch):
    spawned = []

    class FakeTask:
        def done(self):
            return False

    def fake_spawn(coro):
        spawned.append(coro)
        return FakeTask()

    monkeypatch.setattr("music.player.taskbag.spawn", fake_spawn)
    player = SimpleNamespace(volume=1.0, vc=None, now_playing_msg=object(),
                             update_now_playing=lambda: asyncio.sleep(0))
    for attr in ("_embed_update_pending", "_embed_update_task", "_volume_reapply_pending", "_volume_reapply_task"):
        setattr(player, attr, None)
    import types
    player._schedule_now_playing_update = types.MethodType(MusicPlayer._schedule_now_playing_update, player)
    MusicPlayer.set_volume(player, 0.5, refresh=False)
    assert player.volume == 0.5 and spawned == []
    # refresh=True coalesces into one debounce worker task (no immediate edit task).
    MusicPlayer.set_volume(player, 0.8)
    assert len(spawned) == 1
    MusicPlayer.set_volume(player, 0.9)
    assert len(spawned) == 1, "rapid volume changes must not spawn another edit task"
    spawned[0].close()
