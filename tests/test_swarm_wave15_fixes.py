"""Regression: birthday countdown on the day itself + guild-scoped birthday list."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from cogs import birthday as bday


def test_next_occurrence_same_day_returns_today():
    now = datetime(2027, 5, 10, 15, 30, tzinfo=timezone.utc)
    nxt = bday._next_occurrence(5, 10, now)
    assert nxt.date() == now.date()


def test_next_occurrence_after_birthday_rolls_to_next_year():
    now = datetime(2027, 5, 11, 0, 1, tzinfo=timezone.utc)
    nxt = bday._next_occurrence(5, 10, now)
    assert (nxt.year, nxt.month, nxt.day) == (2028, 5, 10)


def test_birthday_list_filters_by_guild_members_in_query(monkeypatch):
    captured = {}

    async def fake_upcoming(month, day, limit=10, member_ids=None):
        captured.update(month=month, day=day, limit=limit, member_ids=member_ids)
        return []

    monkeypatch.setattr(bday, "async_get_upcoming_birthdays", fake_upcoming)

    sent = []

    async def send(*args, **kwargs):
        sent.append((args, kwargs))

    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=1, members=[SimpleNamespace(id=111), SimpleNamespace(id=222)]),
        response=SimpleNamespace(send_message=send),
    )

    cog = object.__new__(bday.Birthday)

    async def check(_interaction):
        return {"language": "en"}

    cog._check_module = check

    asyncio.run(bday.Birthday.birthday_list.callback(cog, interaction))

    assert captured["member_ids"] == ["111", "222"]
    assert captured["limit"] == 10
    assert sent and sent[0][1].get("ephemeral") is True
