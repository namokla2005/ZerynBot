"""Regression: deleting a playlist must verify guild ownership before touching tracks."""
import asyncio
import sqlite3

import database as db


TRACK = {
    "title": "s", "url": "https://youtu.be/s", "duration": 100,
    "webpage_url": "https://youtu.be/s", "thumbnail": "", "uploader": "u",
}


def _counts(temp_db, playlist_id):
    with sqlite3.connect(temp_db) as conn:
        playlist = conn.execute(
            "SELECT COUNT(*) FROM music_playlists WHERE id = ?", (playlist_id,)).fetchone()[0]
        tracks = conn.execute(
            "SELECT COUNT(*) FROM music_playlist_tracks WHERE playlist_id = ?", (playlist_id,)).fetchone()[0]
    return playlist, tracks


def test_delete_playlist_wrong_guild_keeps_tracks(temp_db):
    pid = db.create_playlist("g1", "My List")
    db.add_track_to_playlist(pid, TRACK)

    db.delete_playlist(pid, "other-guild")
    assert _counts(temp_db, pid) == (1, 1)

    db.delete_playlist(pid, "g1")
    assert _counts(temp_db, pid) == (0, 0)


def test_async_delete_playlist_wrong_guild_keeps_tracks(temp_db):
    async def scenario():
        pid = await db.async_create_playlist("g1", "My List")
        await db.async_add_track_to_playlist(pid, TRACK)

        await db.async_delete_playlist(pid, "other-guild")
        assert _counts(temp_db, pid) == (1, 1)

        await db.async_delete_playlist(pid, "g1")
        assert _counts(temp_db, pid) == (0, 0)

    asyncio.run(scenario())
