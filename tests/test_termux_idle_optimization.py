"""Virtual-time call-count regressions for the idle stats worker (no network)."""
import asyncio
from types import SimpleNamespace

import pytest
from cogs import stats


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []
        self.arrivals = []

    async def sleep(self, delay):
        self.sleeps.append(delay)
        target = self.now + delay
        while self.arrivals and self.arrivals[0][0] <= target:
            when, callback = self.arrivals.pop(0)
            self.now = when
            await callback()
        self.now = target


class WakeEvent:
    def __init__(self, clock):
        self.clock = clock
        self.pending = False

    def set(self):
        self.pending = True

    def clear(self):
        self.pending = False

    async def wait(self):
        if not self.pending:
            if not self.clock.arrivals:
                self.clock.now = 3600
                raise asyncio.CancelledError
            when, callback = self.clock.arrivals.pop(0)
            self.clock.now = when
            await callback()


def worker(monkeypatch):
    clock = Clock()
    cog = stats.Stats.__new__(stats.Stats)
    cog._stat_buffer = {}
    cog._stats_pending = WakeEvent(clock)

    async def ready():
        pass

    cog.bot = SimpleNamespace(wait_until_ready=ready, is_closed=lambda: clock.now >= 3600)
    monkeypatch.setattr(stats, "asyncio", SimpleNamespace(sleep=clock.sleep))
    # Module-local clock, rather than changing the event loop's own clock.
    monkeypatch.setattr(stats, "time", SimpleNamespace(monotonic=lambda: clock.now), raising=False)
    writes = []

    async def increment(*args):
        writes.append((clock.now, args))

    monkeypatch.setattr(stats, "async_increment_stat", increment)
    return cog, clock, writes


def run_worker(cog):
    async def run():
        try:
            await cog._flush_stats()
        except asyncio.CancelledError:
            pass
    asyncio.run(run())


def test_idle_hour_has_no_periodic_stats_timer(monkeypatch):
    cog, clock, writes = worker(monkeypatch)
    run_worker(cog)
    print(f"IDLE_HOUR sleep_calls={len(clock.sleeps)} db_calls={len(writes)}")
    assert len(clock.sleeps) == 0, "empty stats buffer must not wake every minute"
    assert writes == []


@pytest.mark.parametrize("arrival,deadline", [(1, 60), (59, 60), (125, 180), (180, 180)])
def test_first_event_after_idle_keeps_existing_flush_slot(monkeypatch, arrival, deadline):
    cog, clock, writes = worker(monkeypatch)
    member = SimpleNamespace(guild=SimpleNamespace(id=42))
    clock.arrivals = [(arrival, lambda: cog.on_member_join(member))]
    run_worker(cog)
    assert writes == [(deadline, ("42", "member", "join", 1))]


@pytest.mark.parametrize("kind,expected", [
    ("message", [("42", "message", "total", 1), ("42", "channel_message", "7", 1)]),
    ("join", [("42", "member", "join", 1)]),
    ("leave", [("42", "member", "leave", 1)]),
    ("automod", [("42", "automod", "warn", 1)]),
    ("ticket", [("42", "ticket", "open", 1)]),
])
def test_every_stat_producer_wakes_idle_worker(monkeypatch, kind, expected):
    cog, clock, writes = worker(monkeypatch)
    guild = SimpleNamespace(id=42)
    member = SimpleNamespace(guild=guild)

    async def deliver():
        if kind == "message":
            await cog.on_message(SimpleNamespace(guild=guild, author=SimpleNamespace(bot=False), channel=SimpleNamespace(id=7)))
        elif kind == "join":
            await cog.on_member_join(member)
        elif kind == "leave":
            await cog.on_member_remove(member)
        elif kind == "automod":
            await cog.on_automod_action(guild, member, "warn", "test")
        else:
            await cog.on_ticket_action(guild, member, "open", "test")

    clock.arrivals = [(125, deliver)]
    run_worker(cog)
    assert writes == [(180, args) for args in expected]


def test_burst_and_events_during_db_flush_are_not_lost(monkeypatch):
    cog, clock, writes = worker(monkeypatch)
    member = SimpleNamespace(guild=SimpleNamespace(id=42))
    clock.arrivals = [(1, lambda: cog.on_member_join(member)), (59, lambda: cog.on_member_join(member))]

    async def increment(*args):
        writes.append((clock.now, args))
        if len(writes) == 1:
            clock.now += 7  # The existing cadence starts 60s after DB completion.
            await cog.on_member_remove(member)

    monkeypatch.setattr(stats, "async_increment_stat", increment)
    run_worker(cog)
    assert writes == [(60, ("42", "member", "join", 2)), (127, ("42", "member", "leave", 1))]
    assert cog._stat_buffer == {}


@pytest.mark.parametrize("buffered", [False, True])
def test_unload_cancels_idle_or_timed_wait_and_drains_pending_stats(monkeypatch, buffered):
    async def exercise():
        writes = []
        drains = []

        async def ready():
            pass

        async def increment(*args):
            writes.append(args)

        monkeypatch.setattr(stats, "async_increment_stat", increment)
        monkeypatch.setattr(stats.taskbag, "spawn", lambda coro: drains.append(asyncio.create_task(coro)))
        cog = stats.Stats(SimpleNamespace(wait_until_ready=ready, is_closed=lambda: False))
        await asyncio.sleep(0)
        if buffered:
            await cog.on_member_join(SimpleNamespace(guild=SimpleNamespace(id=42)))
            await asyncio.sleep(0)
        cog.cog_unload()
        await asyncio.gather(cog._flush_task, *drains, return_exceptions=True)
        assert cog._flush_task.cancelled()
        assert writes == ([("42", "member", "join", 1)] if buffered else [])
        assert cog._stat_buffer == {}

    asyncio.run(exercise())
