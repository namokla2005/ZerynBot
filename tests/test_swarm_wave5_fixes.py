"""Regression: Spotify oEmbed URL encoding + guarded player drop."""
import asyncio
from types import SimpleNamespace

import music.extractor as extractor
from music.cog_voice import VoiceLifecycleMixin


class _FakeResp:
    status = 200

    async def json(self):
        return {"title": "Resolved Song"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return _FakeResp()


def test_spotify_oembed_passes_url_as_param(monkeypatch):
    session = _FakeSession()

    async def fake_session():
        return session

    monkeypatch.setattr(extractor, "_get_spotify_session", fake_session)
    query = "https://open.spotify.com/track/abc123?si=xyz"

    title = asyncio.run(extractor._resolve_external_url(query))

    assert title == "Resolved Song"
    assert session.calls[0][0] == "https://open.spotify.com/oembed"
    assert session.calls[0][1] == {"url": query}


class _VoiceDummy(VoiceLifecycleMixin):
    def __init__(self):
        self._players = {}
        self.bot = SimpleNamespace(loop=None)
        self.cancelled = []

    def _cancel_reconnect_task(self, guild_id):
        self.cancelled.append("reconnect")

    def _cancel_grace_task(self, guild_id):
        self.cancelled.append("grace")

    def _cancel_empty_voice_task(self, guild_id):
        self.cancelled.append("empty")


def test_drop_with_expected_player_does_not_remove_replacement():
    dummy = _VoiceDummy()
    old, new = SimpleNamespace(), SimpleNamespace()
    dummy._players[1] = new

    dummy._drop(1, expected_player=old)
    assert dummy._players[1] is new

    dummy._drop(1, expected_player=new)
    assert 1 not in dummy._players
