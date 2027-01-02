"""Regression: RemoveSongSelect must not shadow the i18n helper ``t``.

The loop variable used to be named ``t``; with ``settings=None`` the placeholder
called ``t("music.chon_bai_hat_muon_xoa")`` after the loop and hit
TypeError: 'dict' object is not callable.
"""
import music.views as views


TRACKS = [
    {"id": 1, "title": "First", "duration": 61},
    {"id": 2, "title": "Second", "duration": 0},
]


def test_remove_song_select_without_settings_keeps_translator_callable():
    select = views.RemoveSongSelect(TRACKS, None)
    assert isinstance(select.placeholder, str) and select.placeholder
    assert [opt.label for opt in select.options] == ["1. First", "2. Second"]
    assert [opt.value for opt in select.options] == ["0", "1"]


def test_remove_song_select_with_settings_uses_guild_translator():
    select = views.RemoveSongSelect(TRACKS, {"language": "en"})
    assert isinstance(select.placeholder, str) and select.placeholder
    assert len(select.options) == 2
