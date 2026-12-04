"""Exercise the real worker against a stateful, strict Discord 40009 fake."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace

import discord
import pytest

from cogs.server_builder import ServerBuilder


class StrictHTTP:
    """Server state is separate from cache; reject fields, not just actual moves."""

    def __init__(self, parents, *, can_edit):
        self.state = {cid: {"parent_id": parent, "position": 99} for cid, parent in parents.items()}
        self.calls = []
        if not can_edit:
            self.edit_channel = None

    def apply(self, rows):
        for row in rows:
            self.state[row["id"]].update({key: value for key, value in row.items() if key != "id"})

    async def bulk_channel_update(self, guild_id, rows, *, reason):
        self.calls.append(("bulk", deepcopy(rows), reason))
        if sum("parent_id" in row for row in rows) > 1:
            raise discord.HTTPException(
                SimpleNamespace(status=400, reason="Bad Request"),
                {"code": 40009, "message": "Only one channel can have a parent_id modified at a time"},
            )
        assert guild_id == 7000
        self.apply(rows)

    async def edit_channel(self, channel_id, *, parent_id, position, reason):
        rows = [{"id": channel_id, "parent_id": parent_id, "position": position}]
        self.calls.append(("edit", rows, reason))
        self.apply(rows)


def cached_channels(parents):
    return [SimpleNamespace(id=cid, category_id=parent) for cid, parent in parents.items()]


def run_reorder(http, items, *, source="cache", id_map=None):
    parents = {cid: value["parent_id"] for cid, value in http.state.items()}
    channels = cached_channels(parents)
    guild = SimpleNamespace(id=7000, channels=channels, _state=SimpleNamespace(http=http))
    fetch_calls = []

    async def fetch_channels():
        fetch_calls.append(True)
        if source in ("fetch_error", "unknown"):
            raise RuntimeError("offline fetch failure")
        return cached_channels(parents) if source == "fresh" else []

    if source == "fresh":
        # Fresh fetch must win over a stale cache.
        guild.channels = cached_channels({cid: None for cid in parents})
    elif source == "unknown":
        guild.channels = []
    elif source == "partial":
        guild.channels = [ch for ch in channels if ch.id not in (11, 12, 13)]
    elif source == "category_object":
        guild.channels = [
            SimpleNamespace(id=cid, category_id=None, category=SimpleNamespace(id=parent) if parent else None)
            for cid, parent in parents.items()
        ]
    if source != "cache":
        guild.fetch_channels = fetch_channels
    cog = ServerBuilder.__new__(ServerBuilder)
    # Keep both _run_operation and _rest_call real; no task loop or database needed.
    asyncio.run(cog._run_operation(
        job_id="offline-parent-regression", guild=guild,
        operation={"op": "bulk_reorder", "items": items}, options={},
        id_map=id_map or {}, discovered_bindings={}, reason="offline regression",
        logs=[], pending_role=None, verify_channel_id=None, verify_refs=set(),
        step_label="Reorder", remaining_cost=1.5,
    ))
    return fetch_calls


@pytest.mark.parametrize("can_edit", [True, False], ids=["edit", "bulk-fallback"])
@pytest.mark.parametrize("source", ["cache", "fresh", "fetch_error", "unknown", "partial", "category_object"])
def test_mixed_moves_detach_unchanged_and_final_order(can_edit, source):
    parents = {100: None, 200: None, 11: 100, 12: 200, 13: 100, 14: 200, 15: None}
    http = StrictHTTP(parents, can_edit=can_edit)
    items = [
        {"id": "200", "type": 4, "position": 0, "parent_id": None},
        {"id": "100", "type": 4, "position": 1, "parent_id": "200"},
        {"id": "11", "parent_id": "200", "position": 2},
        {"id": "12", "parent_id": "100", "position": 0},
        {"id": "13", "parent_id": None, "position": 0},
        {"id": "14", "parent_id": "200", "position": 1},
        {"id": "15", "parent_id": None, "position": 1},
    ]
    run_reorder(http, items, source=source)
    # Unknown channels must be explicitly moved, including a desired root parent.
    moved_ids = [11, 12, 13, 14, 15] if source == "unknown" else [11, 12, 13]
    expected_moves = [
        {"id": int(item["id"]), "position": item["position"], "parent_id": int(item["parent_id"]) if item["parent_id"] else None}
        for item in items if int(item["id"]) in moved_ids
    ]
    assert http.calls[:-1] == [
        ("edit" if can_edit else "bulk", [row], "offline regression") for row in expected_moves
    ]
    expected_order = [{"id": int(item["id"]), "position": item["position"]} for item in items]
    assert http.calls[-1] == ("bulk", expected_order, "offline regression")
    expected_parents = {**parents, 11: 200, 12: 100, 13: None}
    assert http.state == {
        row["id"]: {"parent_id": expected_parents[row["id"]], "position": row["position"]}
        for row in expected_order
    }
    assert sorted((cid for cid in (11, 14)), key=lambda cid: http.state[cid]["position"]) == [14, 11]


@pytest.mark.parametrize("can_edit", [True, False])
@pytest.mark.parametrize("with_parents", [True, False], ids=["unchanged-parents", "positions-only"])
def test_order_only_never_sends_parent_fields(can_edit, with_parents):
    http = StrictHTTP({11: 100, 12: 100, 13: None}, can_edit=can_edit)
    items = [{"id": str(cid), "position": pos} for pos, cid in enumerate((12, 11, 13))]
    if with_parents:
        for item in items:
            item["parent_id"] = "100" if item["id"] != "13" else None
    fetched = run_reorder(http, items, source="fresh")
    expected = [{"id": int(item["id"]), "position": item["position"]} for item in items]
    assert http.calls == [("bulk", expected, "offline regression")]
    assert bool(fetched) is with_parents
    assert http.state == {
        row["id"]: {"parent_id": None if row["id"] == 13 else 100, "position": row["position"]}
        for row in expected
    }


@pytest.mark.parametrize("can_edit", [True, False])
def test_temp_ids_resolve_before_individual_moves(can_edit):
    http = StrictHTTP({100: None, 11: None, 12: None}, can_edit=can_edit)
    run_reorder(http, [
        {"temp_id": "cat", "type": 4, "position": 0, "parent_id": None},
        {"temp_id": "first", "parent_temp_id": "cat", "position": 1},
        {"id": "12", "parent_temp_id": "cat", "position": 0},
    ], id_map={"cat": "100", "first": "11"})
    assert [rows[0]["id"] for _, rows, _ in http.calls[:-1]] == [11, 12]
    assert http.state == {
        100: {"parent_id": None, "position": 0},
        11: {"parent_id": 100, "position": 1},
        12: {"parent_id": 100, "position": 0},
    }
    assert all("parent_id" not in row for row in http.calls[-1][1])


def test_strict_fake_reproduces_40009_even_for_unchanged_parents():
    http = StrictHTTP({11: 100, 12: 100}, can_edit=False)
    with pytest.raises(discord.HTTPException) as caught:
        asyncio.run(http.bulk_channel_update(7000, [
            {"id": 11, "parent_id": 100, "position": 1},
            {"id": 12, "parent_id": 100, "position": 0},
        ], reason="offline regression"))
    assert caught.value.status == 400
    assert caught.value.code == 40009
    assert http.state[11]["position"] == 99
