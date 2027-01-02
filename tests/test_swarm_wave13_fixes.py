"""Regression: welcome/goodbye preview must escape dynamic text before innerHTML."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_welcome_preview_escapes_dynamic_values():
    html = (ROOT / "dashboard/templates/welcome.html").read_text(encoding="utf-8")
    for needle in (
        "function escapeHtmlW(s)",
        "const safeUser = escapeHtmlW(USER_NAME_W);",
        "const safeGuild = escapeHtmlW(GUILD_NAME_W);",
        "return escapeHtmlW(text)",
        "<strong>${escapeHtmlW(USER_NAME_W)}</strong>",
    ):
        assert needle in html, needle
