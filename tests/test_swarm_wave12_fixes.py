"""Regression: admin activity log rendering must escape API-provided fields."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_admin_activity_log_escapes_dynamic_fields():
    html = (ROOT / "dashboard/templates/admin.html").read_text(encoding="utf-8")
    for needle in (
        "escapeHtml(formatLogTime(log.created_at, log.created_at_formatted))",
        "escapeHtml(log.guild_name || (log.guild_id ? 'Guild ' + log.guild_id : 'Toàn cục / DM'))",
        "escapeHtml(log.user_name || (log.user_id ? 'User ' + log.user_id : 'Hệ thống'))",
        "${escapeHtml(log.guild_id)}",
        "${escapeHtml(log.user_id)}",
        "${escapeHtml(cmdName)}",
        "${escapeHtml(log.details)}",
        "${escapeHtml(badgeText)}",
    ):
        assert needle in html, needle
