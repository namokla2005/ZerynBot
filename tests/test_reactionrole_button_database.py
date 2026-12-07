"""Reaction-role button persistence; real SQLite, no Discord/network access."""
import asyncio
import sqlite3

import pytest

import database as db


@pytest.mark.parametrize("emoji,label,style", [
    ("", "Choose role 'one'", "primary"),
    ("star", "", "secondary"),
    ("star", "Choose role", "success"),
    ("fire", "Danger", "danger"),
])
def test_button_fields_round_trip_on_create_and_update(temp_db, emoji, label, style):
    item = {"emoji": emoji, "label": label, "style": style, "role_id": "role"}
    data = {"name": "Buttons", "channel_id": "channel", "mode": "buttons"}
    panel_id = db.save_reaction_roles_panel("guild", data, [item])
    panel = db.get_reaction_roles_panel(panel_id, "guild")
    assert panel is not None
    assert panel["mode"] == "buttons"
    assert {key: panel["items"][0][key] for key in item} == item
    assert db.get_reaction_roles_panels("guild") == [panel]
    assert db.get_reaction_roles_panels("other") == []
    assert db.get_reaction_roles_panel(panel_id, "other") is None
    data.update(id=panel_id, name="Updated")
    updated = dict(item, label=label + " updated", style="danger")
    assert db.save_reaction_roles_panel("guild", data, [updated]) == panel_id
    panel = db.get_reaction_roles_panel(panel_id, "guild")
    assert panel["mode"] == "buttons"
    assert {key: panel["items"][0][key] for key in updated} == updated


def test_omitted_fields_keep_legacy_defaults_on_create_and_update(temp_db):
    data = {"name": "Legacy", "channel_id": "channel"}
    item = {"emoji": "star", "role_id": "role"}
    panel_id = db.save_reaction_roles_panel("guild", data, [item])
    panel = db.get_reaction_roles_panel(panel_id, "guild")
    assert panel["mode"] == "reaction"
    assert panel["items"][0]["label"] == ""
    assert panel["items"][0]["style"] == "secondary"
    db.save_reaction_roles_panel("guild", dict(data, id=panel_id, mode="buttons"), [item])
    db.save_reaction_roles_panel("guild", dict(data, id=panel_id), [item])
    assert db.get_reaction_roles_panel(panel_id, "guild")["mode"] == "reaction"


def _button_panel():
    panel_id = db.save_reaction_roles_panel(
        "guild", {"name": "Buttons", "channel_id": "channel", "mode": "buttons"},
        [{"emoji": "star", "label": "Role", "style": "success", "role_id": "role"}],
    )
    db.update_reaction_roles_message_id(panel_id, "guild", "message")
    item_id = db.get_reaction_roles_panel(panel_id, "guild")["items"][0]["id"]
    return panel_id, item_id


def test_button_lookup_is_exported_and_returns_joined_item(temp_db):
    assert "async_get_reaction_role_button" in db.__all__
    panel_id, item_id = _button_panel()
    row = asyncio.run(db.async_get_reaction_role_button(
        panel_id, item_id, "guild", "channel", "message"))
    assert row is not None
    assert {key: row[key] for key in (
        "id", "panel_id", "guild_id", "channel_id", "message_id", "mode",
        "role_id", "emoji", "label", "style", "panel_name",
    )} == {
        "id": item_id, "panel_id": panel_id, "guild_id": "guild",
        "channel_id": "channel", "message_id": "message", "mode": "buttons",
        "role_id": "role", "emoji": "star", "label": "Role", "style": "success",
        "panel_name": "Buttons",
    }


@pytest.mark.parametrize("field,value", [
    (0, 99999), (1, 99999), (2, "other-guild"), (3, "other-channel"),
    (4, "old-message"), (4, None), (2, "guild' OR 1=1 --"),
])
def test_button_lookup_rejects_scope_mismatch(temp_db, field, value):
    panel_id, item_id = _button_panel()
    args = [panel_id, item_id, "guild", "channel", "message"]
    args[field] = value
    assert asyncio.run(db.async_get_reaction_role_button(*args)) is None


def test_button_lookup_rejects_item_from_another_panel(temp_db):
    panel_id, item_id = _button_panel()
    other_id, other_item = _button_panel()
    assert asyncio.run(db.async_get_reaction_role_button(
        panel_id, other_item, "guild", "channel", "message")) is None
    assert asyncio.run(db.async_get_reaction_role_button(
        other_id, item_id, "guild", "channel", "message")) is None


@pytest.mark.parametrize("change", ["item", "panel", "message", "mode"])
def test_button_lookup_rejects_deleted_or_stale_configuration(temp_db, change):
    panel_id, item_id = _button_panel()
    if change == "panel":
        assert db.delete_reaction_roles_panel(panel_id, "guild")
    elif change == "message":
        assert db.update_reaction_roles_message_id(panel_id, "guild", "new-message")
    elif change == "item":
        with db.get_db_connection() as conn:
            conn.execute("DELETE FROM reaction_roles_items WHERE id = ?", (item_id,))
            conn.commit()
    else:
        with db.get_db_connection() as conn:
            conn.execute("UPDATE reaction_roles_panels SET mode = ? WHERE id = ?", ("reaction", panel_id))
            conn.commit()
    assert asyncio.run(db.async_get_reaction_role_button(
        panel_id, item_id, "guild", "channel", "message")) is None


def test_legacy_reaction_lookup_ignores_button_panels(temp_db):
    panel_id, _ = _button_panel()
    assert asyncio.run(db.async_get_reaction_role_item("message", "star")) is None
    assert asyncio.run(db.async_get_reaction_role_item("other", "star")) is None
    legacy_id = db.save_reaction_roles_panel(
        "guild", {"name": "Legacy", "channel_id": "channel"},
        [{"emoji": "star", "role_id": "legacy-role"}],
    )
    db.update_reaction_roles_message_id(legacy_id, "guild", "message")
    assert asyncio.run(db.async_get_reaction_role_item("message", "star")) == "legacy-role"
    assert asyncio.run(db.async_get_reaction_role_item("message", "other")) is None
    assert db.delete_reaction_roles_panel(legacy_id, "guild")
    assert asyncio.run(db.async_get_reaction_role_item("message", "star")) is None


def test_button_tenant_guards_preserve_panel_and_children(temp_db):
    panel_id, _ = _button_panel()
    before = db.get_reaction_roles_panel(panel_id, "guild")
    assert db.save_reaction_roles_panel(
        "other-guild", {"id": panel_id, "name": "Hijacked", "channel_id": "evil", "mode": "reaction"},
        [{"emoji": "bad", "label": "Bad", "style": "danger", "role_id": "bad-role"}],
    ) == 0
    assert not db.update_reaction_roles_message_id(panel_id, "other-guild", "evil")
    assert not db.delete_reaction_roles_panel(panel_id, "other-guild")
    assert db.get_reaction_roles_panel(panel_id, "guild") == before


@pytest.mark.parametrize('presentation_edit', [False, True])
@pytest.mark.parametrize('include_item_id', [False, True])
def test_save_preserves_live_ids_for_unchanged_bindings(temp_db, presentation_edit, include_item_id):
    panel_id, item_id = _button_panel()
    panel = db.get_reaction_roles_panel(panel_id, 'guild')
    assert panel is not None
    if not include_item_id:
        panel['items'][0].pop('id')
    if presentation_edit:
        panel['items'][0].update(label='New label', style='danger')
    db.save_reaction_roles_panel('guild', panel, panel['items'])
    saved = db.get_reaction_roles_panel(panel_id, 'guild')
    assert saved is not None
    assert saved['items'][0]['id'] == item_id
    assert saved['message_id'] == 'message'
    assert asyncio.run(db.async_get_reaction_role_button(
        panel_id, item_id, 'guild', 'channel', 'message')) is not None


@pytest.mark.parametrize('change', ['channel_id', 'mode', 'title', 'description',
    'color', 'image_url', 'thumbnail_url', 'footer_text', 'name',
    'role_id', 'emoji', 'label', 'style', 'message_id', 'deleted'])
def test_compare_and_bind_rejects_changed_snapshot(temp_db, change):
    panel_id, _ = _button_panel()
    before = db.get_reaction_roles_panel(panel_id, 'guild')
    assert before is not None
    changed = dict(before, items=[dict(i) for i in before['items']])
    if change == 'deleted':
        db.delete_reaction_roles_panel(panel_id, 'guild')
    elif change == 'message_id':
        db.update_reaction_roles_message_id(panel_id, 'guild', 'winner')
    else:
        if change in ('role_id', 'emoji', 'label', 'style'):
            changed['items'][0][change] = 'changed'
        else:
            changed[change] = 'changed'
        db.save_reaction_roles_panel('guild', changed, changed['items'])
    current = db.get_reaction_roles_panel(panel_id, 'guild')
    assert not db.update_reaction_roles_message_id(
        panel_id, 'guild', 'loser', expected_panel=before)
    assert db.get_reaction_roles_panel(panel_id, 'guild') == current


def test_compare_and_bind_identical_save_and_foreign_scope(temp_db):
    panel_id, _ = _button_panel()
    before = db.get_reaction_roles_panel(panel_id, 'guild')
    assert before is not None
    db.save_reaction_roles_panel('guild', before, before['items'])
    assert not db.update_reaction_roles_message_id(
        panel_id, 'other', 'bad', expected_panel=before)
    assert db.update_reaction_roles_message_id(
        panel_id, 'guild', 'new', expected_panel=before)
    assert not db.update_reaction_roles_message_id(
        panel_id, 'guild', 'loser', expected_panel=before)
    assert db.get_reaction_roles_panel(panel_id, 'guild')['message_id'] == 'new'


def test_compare_and_bind_holds_writer_lock_across_snapshot_read(temp_db, monkeypatch):
    from contextlib import contextmanager
    from database import tickets
    panel_id, _ = _button_panel()
    snapshot = db.get_reaction_roles_panel(panel_id, 'guild')
    blocked = []
    original_connect = tickets._connect_sync

    @contextmanager
    def traced_connect():
        with original_connect() as conn:
            def trace(sql):
                if sql.startswith('SELECT * FROM reaction_roles_panels'):
                    with sqlite3.connect(temp_db, timeout=0) as competing:
                        try:
                            competing.execute(
                                'UPDATE reaction_roles_panels SET title = ? WHERE id = ?',
                                ('racing edit', panel_id))
                        except sqlite3.OperationalError as exc:
                            blocked.append(str(exc))
            conn.set_trace_callback(trace)
            yield conn
    monkeypatch.setattr(tickets, '_connect_sync', traced_connect)
    assert db.update_reaction_roles_message_id(
        panel_id, 'guild', 'new', expected_panel=snapshot)
    assert blocked == ['database is locked']


@pytest.mark.parametrize('change', ['role_id', 'emoji', 'deleted'])
def test_save_never_reuses_id_for_changed_binding(temp_db, change):
    panel_id, item_id = _button_panel()
    before = db.get_reaction_roles_panel(panel_id, 'guild')
    assert before is not None
    items = before['items']
    if change == 'deleted':
        items = []
    else:
        items[0][change] = 'different'
    db.save_reaction_roles_panel('guild', before, items)
    saved = db.get_reaction_roles_panel(panel_id, 'guild')
    assert saved['message_id'] == 'message'
    assert all(i['id'] != item_id for i in saved['items'])
    assert asyncio.run(db.async_get_reaction_role_button(
        panel_id, item_id, 'guild', 'channel', 'message')) is None
    # Re-adding even the original binding may not resurrect a deleted ID.
    db.save_reaction_roles_panel('guild', before, [dict(
        id=item_id, emoji='star', role_id='role', label='Role')])
    assert db.get_reaction_roles_panel(panel_id, 'guild')['items'][0]['id'] != item_id


def test_old_schema_migrates_additively_and_idempotently(tmp_path):
    path = str(tmp_path / "legacy.db")
    old_path = db.get_db_path()
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE reaction_roles_panels (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL,
                channel_id TEXT NOT NULL, name TEXT NOT NULL, title TEXT,
                description TEXT, color TEXT DEFAULT '#5865F2', image_url TEXT,
                thumbnail_url TEXT, footer_text TEXT, message_id TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE reaction_roles_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, panel_id INTEGER NOT NULL,
                emoji TEXT NOT NULL, role_id TEXT NOT NULL,
                FOREIGN KEY(panel_id) REFERENCES reaction_roles_panels(id) ON DELETE CASCADE);
            INSERT INTO reaction_roles_panels (id,guild_id,channel_id,name,message_id)
                VALUES (41,'guild','channel','legacy','message');
            INSERT INTO reaction_roles_items (id,panel_id,emoji,role_id)
                VALUES (51,41,'star','role');
        """)
    db.set_db_path(path)
    try:
        db.init_db()
        with sqlite3.connect(path) as conn:
            tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        db.init_db()
        panel = db.get_reaction_roles_panel(41, "guild")
        assert panel["mode"] == "reaction"
        assert panel["items"][0] == {
            "id": 51, "panel_id": 41, "emoji": "star", "role_id": "role",
            "label": "", "style": "secondary",
        }
        assert asyncio.run(db.async_get_reaction_role_item("message", "star")) == "role"
        with sqlite3.connect(path) as conn:
            assert tables == conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
            for table, column, default in (
                ("reaction_roles_panels", "mode", "'reaction'"),
                ("reaction_roles_items", "label", "''"),
                ("reaction_roles_items", "style", "'secondary'"),
            ):
                columns = {row[1]: row for row in conn.execute(f"PRAGMA table_info({table})")}
                assert columns[column][2:5] == ("TEXT", 1, default)
    finally:
        db.set_db_path(old_path)
