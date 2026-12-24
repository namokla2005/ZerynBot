"""Playlist ownership: autocomplete /playlist chi hien playlist cua nguoi go lenh,
nut Yeu thich cung vay, va DB loc dung theo creator_id."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import cogs.music as music_cog
import database
import music.views as views


def _inter(guild_id=1, user_id=10):
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        user=SimpleNamespace(id=user_id),
    )


def test_autocomplete_lists_only_own_playlists_and_filters(monkeypatch):
    calls = []

    async def fake_by_creator(gid, uid):
        calls.append((gid, uid))
        return [
            {"id": 3, "name": "Chill", "creator_id": "10"},
            {"id": 2, "name": "Workout", "creator_id": "10"},
            {"id": 1, "name": "Cua nguoi khac", "creator_id": "99"},
        ]

    monkeypatch.setattr(database, "async_get_playlists_by_creator", fake_by_creator)

    choices = asyncio.run(music_cog._owned_playlist_choices(_inter(), ""))
    assert calls == [(1, 10)] or calls == [("1", "10")]
    assert [c.value for c in choices] == ["Chill", "Workout"]

    filtered = asyncio.run(music_cog._owned_playlist_choices(_inter(), "wo"))
    assert [c.value for c in filtered] == ["Workout"]


def test_autocomplete_handles_missing_guild_and_db_error(monkeypatch):
    assert asyncio.run(music_cog._owned_playlist_choices(SimpleNamespace(guild=None, user=SimpleNamespace(id=1)), "")) == []

    async def boom(gid, uid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(database, "async_get_playlists_by_creator", boom)
    assert asyncio.run(music_cog._owned_playlist_choices(_inter(202), "")) == []


def test_autocomplete_caps_at_25(monkeypatch):
    async def fake_by_creator(gid, uid):
        return [{"id": i, "name": f"pl-{i}", "creator_id": "10"} for i in range(40)]

    monkeypatch.setattr(database, "async_get_playlists_by_creator", fake_by_creator)
    choices = asyncio.run(music_cog._owned_playlist_choices(_inter(303), ""))
    assert len(choices) == 25


def test_autocomplete_callbacks_registered_on_commands():
    for name in ("playlist_add", "playlist_play", "playlist_show", "playlist_remove", "playlist_removesong"):
        cmd = getattr(music_cog.Music, name)
        params = {p.name: p for p in cmd.app_command.parameters}
        assert params["name"].autocomplete is True, name


def test_db_query_filters_creator_and_is_exported(monkeypatch):
    import database as db
    assert hasattr(db, "async_get_playlists_by_creator")

    executed = []
    rows = [{"id": 5, "guild_id": "1", "name": "Mine", "creator_id": "10"}]

    class Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def fetchall(self):
            return rows

    class Conn:
        row_factory = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def execute(self, sql, params):
            executed.append((sql, params))
            return Cur()

    monkeypatch.setattr("database.music._connect_async", lambda: Conn())
    out = asyncio.run(db.music.async_get_playlists_by_creator("1", 10))
    assert out == rows
    assert executed and "creator_id = ?" in executed[0][0]
    assert executed[0][1] == ("1", "10")


def test_favorite_button_hides_other_users_playlists(monkeypatch):
    async def scenario():
        player = SimpleNamespace(
            guild=SimpleNamespace(id=1), vc=None, cog=None,
            current=SimpleNamespace(title="t", url="https://youtu.be/x", duration=10),
        )
        registry = {1: player}
        cog = SimpleNamespace(_get=registry.get)
        player.cog = cog
        shell = views.MusicControlView(cog=cog)
        playlists = [
            {"id": 1, "name": "Cua toi", "creator_id": "10"},
            {"id": 2, "name": "Cua nguoi khac", "creator_id": "99"},
        ]
        monkeypatch.setattr(views, "async_get_playlists", AsyncMock(return_value=playlists))
        monkeypatch.setattr(views, "async_get_guild_settings", AsyncMock(return_value={"language": "vi"}))
        monkeypatch.setattr(views, "_player_voice_error", lambda *a, **k: None)
        inter = SimpleNamespace(
            guild=player.guild, guild_id=1, user=SimpleNamespace(id=10),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            message=SimpleNamespace(edit=AsyncMock()),
        )
        await shell.btn_favorite.callback(inter)
        view = inter.followup.send.await_args.kwargs["view"]
        select = next(c for c in view.children if isinstance(c, views.FavoritePlaylistSelect))
        assert [o.label for o in select.options] == ["Cua toi"]
    asyncio.run(scenario())


def test_favorite_select_rejects_foreign_playlist(monkeypatch):
    async def scenario():
        track = SimpleNamespace(title="t", url="https://youtu.be/x", duration=10, thumbnail="", uploader="u")
        view = views.FavoritePlaylistView(
            [{"id": 9, "name": "Cua nguoi khac", "creator_id": "99"}],
            track, 1, {"language": "vi"}, owner_id=10,
        )
        select = next(c for c in view.children if isinstance(c, views.FavoritePlaylistSelect))
        select._values = ["0"]
        monkeypatch.setattr(views, "async_add_track_to_playlist", AsyncMock(return_value=1))
        inter = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(), edit_message=AsyncMock()),
        )
        await select.callback(inter)
        views.async_add_track_to_playlist.assert_not_awaited()
        assert inter.response.send_message.await_args.args[0] == views.tr({"language": "vi"}, "music.favorite_error")
    asyncio.run(scenario())


def test_favorite_button_no_playlists_when_only_others_exist(monkeypatch):
    async def scenario():
        player = SimpleNamespace(guild=SimpleNamespace(id=1), vc=None, cog=None,
                                 current=SimpleNamespace(title="t", url="u", duration=1))
        registry = {1: player}
        cog = SimpleNamespace(_get=registry.get)
        player.cog = cog
        shell = views.MusicControlView(cog=cog)
        monkeypatch.setattr(views, "async_get_playlists", AsyncMock(return_value=[
            {"id": 2, "name": "Cua nguoi khac", "creator_id": "99"},
        ]))
        monkeypatch.setattr(views, "async_get_guild_settings", AsyncMock(return_value={"language": "vi"}))
        monkeypatch.setattr(views, "_player_voice_error", lambda *a, **k: None)
        inter = SimpleNamespace(
            guild=player.guild, guild_id=1, user=SimpleNamespace(id=10),
            response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
            message=SimpleNamespace(edit=AsyncMock()),
        )
        await shell.btn_favorite.callback(inter)
        assert inter.followup.send.await_args.args[0] == views.tr({"language": "vi"}, "music.no_playlists")
        assert "view" not in inter.followup.send.await_args.kwargs
    asyncio.run(scenario())
