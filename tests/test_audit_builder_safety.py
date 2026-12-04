"""Offline regressions for audit F02/F03, using the real planner and worker."""
import asyncio
from types import SimpleNamespace as NS

import discord
import pytest

from test_server_builder import FakeGuild, FakeChannel, _new_cog


def run_job(guild, operations, actor="111", bindings=None, options=None):
    import database as db
    job = db.create_server_builder_job(str(guild.id), actor,
        {"operations": operations, "bindings": bindings or {}},
        options or {"safe_mode": False, "confirm_deletions": True, "auto_bind_modules": False,
         "send_guides": False}, len(operations), 0)
    _, cog = _new_cog(guild)
    asyncio.run(cog._execute_job(asyncio.run(db.async_claim_next_server_builder_job())))
    return db.get_server_builder_job(job["id"])


def member(guild, **permissions):
    actor = NS(id=111, guild_permissions=discord.Permissions(**permissions),
               top_role=NS(position=20), roles=[guild.default_role])
    guild._members[111] = actor
    return actor


def create_op(name="new"):
    return {"op": "create_channel", "temp_id": name, "name": name, "type": 0}


@pytest.mark.parametrize("present,allowed", [(False, False), (True, False), (True, True)])
def test_channel_only_worker_rechecks_actor(temp_db, present, allowed):
    guild = FakeGuild()
    if present:
        member(guild, manage_channels=allowed, view_channel=True)
    done = run_job(guild, [create_op()])
    assert len(guild.channels) == int(allowed)
    assert done["status"] == ("completed" if allowed else "failed")


def test_worker_rechecks_between_operations(temp_db):
    guild = FakeGuild()
    member(guild, manage_channels=True, view_channel=True)
    original = guild.create_text_channel
    async def create_then_leave(**kwargs):
        channel = await original(**kwargs)
        guild._members.clear()
        return channel
    guild.create_text_channel = create_then_leave
    done = run_job(guild, [create_op("first"), create_op("second")])
    assert [ch.name for ch in guild.channels] == ["first"]
    assert done["status"] == "failed"


@pytest.mark.parametrize("op", [
    {"op": "update_channel", "channel_id": "42", "changes": {"name": "changed"}},
    {"op": "delete_channel", "channel_id": "42"},
    {"op": "bulk_reorder", "items": [{"id": "42", "position": 1}]},
])
def test_worker_channel_overwrite_denies_manage_channels(temp_db, op):
    guild = FakeGuild()
    actor = member(guild, manage_channels=True, view_channel=True)
    channel = FakeChannel(42, "private", 0, guild)
    channel.permissions_for = lambda who: discord.Permissions(view_channel=True)
    guild.channels.append(channel)
    done = run_job(guild, [op])
    assert done["status"] == "failed"
    assert not channel.edits and not channel.deleted
    assert not guild._state.http.bulk_calls


@pytest.mark.parametrize("allowed", [False, True])
def test_dashboard_channel_creation_requires_actor_permission(temp_db, allowed):
    from dashboard.app import app
    from dashboard.blueprints import server_builder as bp
    actor = {"is_owner": False, "administrator": False, "manage_channels": allowed,
             "manage_roles": False, "bitfield": 1040 if allowed else 32,
             "member_role_ids": [], "user_top_role_pos": 20}
    with app.app_context():
        result = bp._enforce_actor_privilege_bounds({"operations": [create_op()]},
            {"roles": [], "categories": [], "uncategorized": []},
            {"bot_permissions": {"administrator": True}}, actor, user_id="111")
        if allowed:
            assert result is None
        else:
            assert result[1] == 403
            assert "manage_channels" in result[0].get_json()["missing"]


@pytest.mark.parametrize("kind", ["role", "channel", "category"])
def test_failed_prerequisite_stops_before_destructive_operations(temp_db, kind):
    from test_server_builder import FakeRole
    guild = FakeGuild()
    old = FakeRole(42, "old", position=1, guild=guild)
    guild.roles.append(old)
    async def fail(**kwargs):
        raise RuntimeError("simulated create failure")
    if kind == "role":
        guild.create_role = fail
        first = {"op": "create_role", "temp_id": "replacement", "name": "replacement"}
    elif kind == "category":
        guild.create_category = fail
        first = {"op": "create_category", "temp_id": "replacement", "name": "replacement"}
    else:
        guild.create_text_channel = fail
        first = create_op("replacement")
    done = run_job(guild, [first, {"op": "delete_role", "role_id": "42"}], actor="1")
    assert not old.deleted
    assert done["status"] == "failed"
    assert done["completed_steps"] == 1
    assert "stopp" in done["error_message"].lower()


@pytest.mark.parametrize("headroom", [0, 1])
@pytest.mark.parametrize("resource,limit", [("roles", 250), ("channels", 500), ("category_children", 50)])
def test_planner_rejects_peak_capacity_even_when_deletions_confirmed(resource, limit, headroom):
    import copy
    from test_server_builder import _import_engine
    engine = _import_engine()
    limit -= headroom
    current = {"roles": [], "categories": [], "uncategorized": []}
    if resource == "roles":
        current["roles"] = [{"id": str(i + 1), "name": f"old{i}", "position": i,
                              "is_everyone": i == 0} for i in range(limit)]
        target = copy.deepcopy(current)
        target["roles"].pop()
        target["roles"].append({"temp_id": "replacement", "name": "replacement", "position": 1})
    else:
        children = [{"id": str(i + 100), "name": f"old{i}", "type": 0, "position": i}
                    for i in range(limit)]
        if resource == "channels":
            current["uncategorized"] = children
            target = copy.deepcopy(current)
            target_list = target["uncategorized"]
        else:
            current["categories"] = [{"id": "2", "name": "cat", "channels": children}]
            target = copy.deepcopy(current)
            target_list = target["categories"][0]["channels"]
        target_list.pop()
        target_list.append({"temp_id": "replacement", "name": "replacement", "type": 0})
    diff = engine.compute_diff(current, target, safe_mode=False, confirm_deletions=True)
    assert bool(diff["errors"]) is (headroom == 0), diff
    assert bool(diff["operations"]) is (headroom == 1)


@pytest.mark.parametrize("permission,op", [
    ("manage_channels", {"op": "create_channel", "category_id": "50", "name": "new", "type": 0}),
    ("manage_channels", {"op": "update_channel", "channel_id": "42", "changes": {"category_id": {"old": None, "new": "50"}}}),
    ("manage_channels", {"op": "bulk_reorder", "items": [{"id": "42", "parent_id": "50", "position": 0}]}),
    ("manage_roles", {"op": "update_overwrites", "channel_id": "42", "overwrites": []}),
    ("manage_roles", {"op": "sync_permissions", "channel_id": "42", "category_id": "50"}),
])
@pytest.mark.parametrize("allowed", [False, True])
def test_operation_specific_scopes_real_worker(temp_db, permission, op, allowed):
    from test_server_builder import FakeCategory
    guild = FakeGuild()
    actor = member(guild, view_channel=True, manage_channels=True, manage_roles=True)
    source = FakeChannel(42, "source", 0, guild)
    destination = FakeCategory(50, "destination", guild)
    scoped = discord.Permissions(view_channel=True, manage_channels=True, manage_roles=True)
    setattr(scoped, permission, allowed)
    source.permissions_for = lambda who: (scoped if op["op"] == "update_overwrites" else actor.guild_permissions)
    destination.permissions_for = lambda who: scoped
    guild.channels.extend([source, destination])
    guild.categories.append(destination)
    done = run_job(guild, [op])
    assert done["status"] == ("completed" if allowed else "failed"), done
    if allowed:
        assert (len(guild.channels) == 3 if op["op"] == "create_channel" else
                bool(guild._state.http.bulk_calls) if op["op"] == "bulk_reorder" else bool(source.edits))
    else:
        assert len(guild.channels) == 2
        assert not source.edits and not guild._state.http.bulk_calls


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
def test_role_binding_rechecks_actor_manage_roles(temp_db, explicit, allowed):
    import database as db
    from test_server_builder import FakeRole
    guild = FakeGuild()
    member(guild, manage_guild=True, manage_roles=allowed)
    guild.roles.append(FakeRole(42, "member", position=1, guild=guild))
    bindings = {"autoroles_user": "42"}
    done = run_job(guild, [{"op": "bind_modules", "bindings": bindings}] if explicit else [],
                   bindings=bindings, options={"auto_bind_modules": True, "send_guides": False})
    assert done["status"] == ("completed" if allowed else "failed")
    import json
    assert json.loads(db.get_guild_settings(str(guild.id)).get("autoroles_user") or "[]") == (["42"] if allowed else [])


def test_successful_role_replacement_keeps_destructive_jobs_working(temp_db):
    from test_server_builder import FakeRole
    guild = FakeGuild()
    member(guild, manage_roles=True)
    old = FakeRole(42, "old", position=1, guild=guild)
    guild.roles.append(old)
    done = run_job(guild, [{"op": "create_role", "temp_id": "new_role", "name": "replacement"},
                           {"op": "delete_role", "role_id": "42"}])
    assert done["status"] == "completed", done
    assert old.deleted
    assert [role.name for role in guild.roles] == ["@everyone", "replacement"]


@pytest.mark.parametrize("op", [
    {"op": "create_role", "temp_id": "new", "name": "admin", "permissions": ["administrator"]},
    {"op": "create_role", "temp_id": "new", "name": "admin", "permissions_bitfield": None, "permissions": ["administrator"]},
    {"op": "update_role", "role_id": "42", "changes": {"permissions": ["administrator"]}},
    {"op": "bind_modules", "bindings": {"autoroles_user": "43"}},
])
def test_worker_rechecks_actor_permission_ceiling(temp_db, op):
    from test_server_builder import FakeRole
    guild = FakeGuild()
    member(guild, manage_guild=True, manage_roles=True)
    original = FakeRole(42, "original", position=1, guild=guild)
    guild.roles.extend([original, FakeRole(43, "admin", position=2, guild=guild,
                                          permissions=discord.Permissions(administrator=True))])
    done = run_job(guild, [op], options={"auto_bind_modules": True, "send_guides": False})
    assert done["status"] == "failed", done
    assert len(guild.roles) == 3
    assert not original.edit_calls


@pytest.mark.parametrize("allowed", [False, True])
@pytest.mark.parametrize("kind", ["create", "reorder", "move", "overwrites"])
def test_dashboard_effective_channel_permissions(temp_db, allowed, kind):
    from dashboard.app import app
    from dashboard.blueprints import server_builder as bp
    permissions = ["view_channel", "manage_channels", "manage_roles"]
    required = "manage_roles" if kind == "overwrites" else "manage_channels"
    scope = {"id": "50", "name": "scope", "overwrites": [
        {"id": "111", "type": "member", "deny": [] if allowed else [required], "allow": []}]}
    current = {"roles": [{"id": "1", "name": "@everyone", "is_everyone": True,
                           "permissions": permissions}],
               "categories": [{**scope, "channels": [{"id": "42", "name": "source", "overwrites": []}]}],
               "uncategorized": []}
    ops = {
        "create": {"op": "create_channel", "category_id": "50", "name": "new", "type": 0},
        "reorder": {"op": "bulk_reorder", "items": [{"id": "42", "parent_id": "50", "position": 0}]},
        "move": {"op": "update_channel", "channel_id": "42", "changes": {"category_id": "50"}},
        "overwrites": {"op": "update_overwrites", "channel_id": "50", "overwrites": []},
    }
    actor = {"bitfield": (1 << 28) | 1040, "manage_channels": True, "manage_roles": True,
             "member_role_ids": [], "user_top_role_pos": 20}
    with app.app_context():
        result = bp._enforce_actor_privilege_bounds({"operations": [ops[kind]]}, current,
            {"bot_permissions": {"administrator": True}}, actor, user_id="111")
        assert (result is None) is allowed
        if not allowed:
            assert result[1] == 403


@pytest.mark.parametrize("allowed", [False, True])
def test_worker_rechecks_privileged_overwrite_ceiling(temp_db, allowed):
    guild = FakeGuild()
    actor = member(guild, manage_roles=True, view_channel=True, manage_channels=allowed)
    channel = FakeChannel(42, "source", 0, guild)
    channel.permissions_for = lambda who: actor.guild_permissions
    guild.channels.append(channel)
    done = run_job(guild, [{"op": "update_overwrites", "channel_id": "42", "overwrites": [
        {"id": "@everyone", "type": "role", "allow": ["manage_channels"], "deny": []}]}])
    assert done["status"] == ("completed" if allowed else "failed")
    assert bool(channel.edits) is allowed


def test_dashboard_unknown_channel_scope_fails_closed(temp_db):
    from dashboard.app import app
    from dashboard.blueprints import server_builder as bp
    actor = {"manage_channels": True, "bitfield": 1040, "member_role_ids": []}
    with app.app_context():
        result = bp._enforce_actor_privilege_bounds(
            {"operations": [{"op": "bulk_reorder", "items": [{"id": "missing", "position": 1}]}]},
            {"roles": [], "categories": [], "uncategorized": []}, {}, actor, user_id="111")
        assert result is not None
        assert result[1] == 403
