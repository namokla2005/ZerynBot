"""
tickets.py — Panel ticket & reaction roles (sync cho dashboard, async cho bot).

Tách từ `database.py` (Giai đoạn 3.3).
"""

import json
import logging
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

import aiosqlite

from cache import cache

from .conn import _connect_async, _connect_sync, _row_to_dict, get_db_connection, get_db_path

logger = logging.getLogger("ZerynBot.Database")

def get_ticket_panels(guild_id: str) -> List[Dict]:
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        panels = conn.execute(
            "SELECT * FROM ticket_panels WHERE guild_id = ? ORDER BY created_at DESC", (guild_id,)
        ).fetchall()
        
        result = []
        for p in panels:
            p_dict = _row_to_dict(p)
            buttons = conn.execute(
                "SELECT * FROM ticket_buttons WHERE panel_id = ?", (p_dict["id"],)
            ).fetchall()
            p_dict["buttons"] = [_row_to_dict(b) for b in buttons]
            result.append(p_dict)
        return result

def get_ticket_panel(panel_id: int, guild_id: Optional[str] = None) -> Optional[Dict]:
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        if guild_id is None:
            panel = conn.execute(
                "SELECT * FROM ticket_panels WHERE id = ?", (panel_id,)
            ).fetchone()
        else:
            panel = conn.execute(
                "SELECT * FROM ticket_panels WHERE id = ? AND guild_id = ?",
                (panel_id, str(guild_id)),
            ).fetchone()
        if not panel:
            return None
        p_dict = _row_to_dict(panel)
        buttons = conn.execute(
            "SELECT * FROM ticket_buttons WHERE panel_id = ?", (panel_id,)
        ).fetchall()
        p_dict["buttons"] = [_row_to_dict(b) for b in buttons]
        return p_dict

def _save_ticket_buttons(conn, panel_id, buttons):
    # Discord custom IDs must never move between panels or categories.
    old = {str(row['id']): row for row in conn.execute(
        'SELECT * FROM ticket_buttons WHERE panel_id = ? ORDER BY id', (panel_id,)
    )}
    matched = {}
    for i, btn in enumerate(buttons):
        key = str(btn.get('id'))
        if key in old and old[key]['category_id'] == str(btn['category_id']):
            matched[i] = old.pop(key)['id']

    # The editor omits IDs. Reserve exact matches before inferring renames.
    for fields in [('label', 'style'), ('label',), ('style',), ()]:
        for i, btn in enumerate(buttons):
            if i in matched or btn.get('id') is not None:
                continue
            key = next((k for k, row in old.items()
                        if row['category_id'] == str(btn['category_id'])
                        and all(row[f] == btn.get(f, 'primary') for f in fields)), None)
            if key is not None:
                matched[i] = old.pop(key)['id']

    conn.executemany('DELETE FROM ticket_buttons WHERE panel_id = ? AND id = ?',
                     ((panel_id, key) for key in old))
    for i, btn in enumerate(buttons):
        values = (btn['label'], btn.get('style', 'primary'), panel_id)
        if i in matched:
            conn.execute('UPDATE ticket_buttons SET label = ?, style = ? WHERE panel_id = ? AND id = ?',
                         (*values, matched[i]))
        else:
            conn.execute('INSERT INTO ticket_buttons (label, style, panel_id, category_id) VALUES (?, ?, ?, ?)',
                         (*values, btn['category_id']))


def save_ticket_panel(guild_id: str, panel_data: dict, buttons_data: List[dict]) -> int:
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        panel_id = panel_data.get("id")
        
        if panel_id:
            cur = conn.execute(
                """UPDATE ticket_panels 
                   SET name = ?, channel_id = ?, title = ?, description = ?, color = ?, 
                       image_url = ?, thumbnail_url = ?, footer_text = ?, support_role_id = ?
                   WHERE id = ? AND guild_id = ?""",
                (
                    panel_data["name"], panel_data["channel_id"], panel_data.get("title"),
                    panel_data.get("description"), panel_data.get("color", "#5865F2"),
                    panel_data.get("image_url"), panel_data.get("thumbnail_url"),
                    panel_data.get("footer_text"), panel_data.get("support_role_id"),
                    panel_id, guild_id
                )
            )
            if cur.rowcount != 1:
                return 0
        else:
            cursor = conn.execute(
                """INSERT INTO ticket_panels 
                   (guild_id, name, channel_id, title, description, color, image_url, thumbnail_url, footer_text, support_role_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    guild_id, panel_data["name"], panel_data["channel_id"], panel_data.get("title"),
                    panel_data.get("description"), panel_data.get("color", "#5865F2"),
                    panel_data.get("image_url"), panel_data.get("thumbnail_url"),
                    panel_data.get("footer_text"), panel_data.get("support_role_id")
                )
            )
            panel_id = cursor.lastrowid
            
        _save_ticket_buttons(conn, panel_id, buttons_data)
        conn.commit()
        return panel_id

def delete_ticket_panel(panel_id: int, guild_id: str) -> bool:
    with _connect_sync() as conn:
        cur = conn.execute(
            "DELETE FROM ticket_panels WHERE id = ? AND guild_id = ?",
            (panel_id, str(guild_id)),
        )
        if cur.rowcount != 1:
            return False
        conn.execute("DELETE FROM ticket_buttons WHERE panel_id = ?", (panel_id,))
        conn.commit()
        return True

def update_panel_message_id(panel_id: int, guild_id: str, message_id: str) -> bool:
    with _connect_sync() as conn:
        cur = conn.execute(
            "UPDATE ticket_panels SET message_id = ? WHERE id = ? AND guild_id = ?",
            (message_id, panel_id, str(guild_id)),
        )
        conn.commit()
        return cur.rowcount == 1

def get_reaction_roles_panels(guild_id: str) -> List[Dict]:
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        panels = conn.execute(
            "SELECT * FROM reaction_roles_panels WHERE guild_id = ? ORDER BY created_at DESC", (guild_id,)
        ).fetchall()
        
        result = []
        for p in panels:
            p_dict = _row_to_dict(p)
            items = conn.execute(
                "SELECT * FROM reaction_roles_items WHERE panel_id = ?", (p_dict["id"],)
            ).fetchall()
            p_dict["items"] = [_row_to_dict(i) for i in items]
            result.append(p_dict)
        return result

def get_reaction_roles_panel(panel_id: int, guild_id: Optional[str] = None) -> Optional[Dict]:
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        if guild_id is None:
            panel = conn.execute(
                "SELECT * FROM reaction_roles_panels WHERE id = ?", (panel_id,)
            ).fetchone()
        else:
            panel = conn.execute(
                "SELECT * FROM reaction_roles_panels WHERE id = ? AND guild_id = ?",
                (panel_id, str(guild_id)),
            ).fetchone()
        if not panel:
            return None
        p_dict = _row_to_dict(panel)
        items = conn.execute(
            "SELECT * FROM reaction_roles_items WHERE panel_id = ?", (panel_id,)
        ).fetchall()
        p_dict["items"] = [_row_to_dict(i) for i in items]
        return p_dict

def save_reaction_roles_panel(guild_id: str, panel_data: dict, items_data: List[dict]) -> int:
    """Save live configuration while retaining the currently bound message.

    Identical and label/style-only saves keep working binding IDs. Role/emoji
    edits or removals invalidate the affected old controls immediately; channel
    or mode changes may invalidate the whole old panel. Re-send to publish the
    changed appearance/configuration. There is no separate draft/published copy.
    """
    with _connect_sync() as conn:
        conn.row_factory = sqlite3.Row
        panel_id = panel_data.get("id")
        
        if panel_id:
            cur = conn.execute(
                """UPDATE reaction_roles_panels 
                   SET name = ?, channel_id = ?, title = ?, description = ?, color = ?,
                       image_url = ?, thumbnail_url = ?, footer_text = ?, mode = ?
                   WHERE id = ? AND guild_id = ?""",
                (
                    panel_data["name"], panel_data["channel_id"], panel_data.get("title"),
                    panel_data.get("description"), panel_data.get("color", "#5865F2"),
                    panel_data.get("image_url"), panel_data.get("thumbnail_url"),
                    panel_data.get("footer_text"), panel_data.get("mode", "reaction"),
                    panel_id, guild_id
                )
            )
            if cur.rowcount != 1:
                return 0
        else:
            cursor = conn.execute(
                """INSERT INTO reaction_roles_panels 
                   (guild_id, name, channel_id, title, description, color, image_url, thumbnail_url, footer_text, mode)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    guild_id, panel_data["name"], panel_data["channel_id"], panel_data.get("title"),
                    panel_data.get("description"), panel_data.get("color", "#5865F2"),
                    panel_data.get("image_url"), panel_data.get("thumbnail_url"),
                    panel_data.get("footer_text"), panel_data.get("mode", "reaction")
                )
            )
            panel_id = cursor.lastrowid
            
        # A save updates the live configuration, not a separate draft. Keep IDs
        # for unchanged bindings so identical/presentation-only saves leave live
        # controls usable. Changed/deleted bindings intentionally become stale
        # until re-sent; never trust caller-supplied item IDs to rebind a role.
        existing = {}
        for row in conn.execute(
            "SELECT id, role_id, emoji FROM reaction_roles_items WHERE panel_id = ? ORDER BY id",
            (panel_id,),
        ):
            existing.setdefault((row["role_id"], row["emoji"]), []).append(row["id"])
        for item in items_data:
            matches = existing.get((str(item["role_id"]), item["emoji"]), [])
            if matches:
                item_id = matches.pop(0)
                conn.execute(
                    "UPDATE reaction_roles_items SET label = ?, style = ? WHERE id = ? AND panel_id = ?",
                    (item.get("label", ""), item.get("style", "secondary"), item_id, panel_id),
                )
            else:
                conn.execute(
                    """INSERT INTO reaction_roles_items (panel_id, emoji, role_id, label, style)
                       VALUES (?, ?, ?, ?, ?)""",
                    (panel_id, item["emoji"], item["role_id"],
                     item.get("label", ""), item.get("style", "secondary")),
                )
        for matches in existing.values():
            for item_id in matches:
                conn.execute("DELETE FROM reaction_roles_items WHERE id = ? AND panel_id = ?",
                             (item_id, panel_id))
        conn.commit()
        return panel_id

def delete_reaction_roles_panel(panel_id: int, guild_id: str) -> bool:
    with _connect_sync() as conn:
        cur = conn.execute(
            "DELETE FROM reaction_roles_panels WHERE id = ? AND guild_id = ?",
            (panel_id, str(guild_id)),
        )
        if cur.rowcount != 1:
            return False
        conn.execute("DELETE FROM reaction_roles_items WHERE panel_id = ?", (panel_id,))
        conn.commit()
        return True

def update_reaction_roles_message_id(
    panel_id: int, guild_id: str, message_id: str, expected_panel: Optional[dict] = None,
) -> bool:
    """Bind a sent message only if its pre-send snapshot is still current.

    The optional snapshot includes content, channel/mode, item IDs/bindings and
    the previous message. Comparison and update share a short writer transaction;
    callers must perform all Discord/network operations outside this function.
    Three-argument callers retain the existing unconditional scoped update.
    """
    with _connect_sync() as conn:
        if expected_panel is not None:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM reaction_roles_panels WHERE id = ? AND guild_id = ?",
                (panel_id, str(guild_id)),
            ).fetchone()
            if row is None:
                return False
            current = dict(row)
            current["items"] = [dict(item) for item in conn.execute(
                "SELECT * FROM reaction_roles_items WHERE panel_id = ? ORDER BY id", (panel_id,),
            )]
            if current != expected_panel:
                return False
        cur = conn.execute(
            "UPDATE reaction_roles_panels SET message_id = ? WHERE id = ? AND guild_id = ?",
            (message_id, panel_id, str(guild_id)),
        )
        conn.commit()
        return cur.rowcount == 1

async def async_get_all_ticket_panels() -> List[Dict]:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM ticket_panels") as cur:
            panels = await cur.fetchall()
        
        result = []
        for p in panels:
            p_dict = dict(p)
            async with db.execute(
                "SELECT * FROM ticket_buttons WHERE panel_id = ?", (p_dict["id"],)
            ) as btn_cur:
                buttons = await btn_cur.fetchall()
            p_dict["buttons"] = [dict(b) for b in buttons]
            result.append(p_dict)
        return result

async def async_get_ticket_button(button_id: int) -> Optional[Dict]:
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT b.*, p.guild_id, p.support_role_id, p.name as panel_name
               FROM ticket_buttons b
               JOIN ticket_panels p ON b.panel_id = p.id
               WHERE b.id = ?""", (button_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

async def async_get_reaction_role_button(
    panel_id: int, item_id: int, guild_id: str, channel_id: str, message_id: str,
) -> Optional[Dict]:
    """Resolve a button only against its exact, currently published panel scope."""
    async with _connect_async() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """SELECT i.*, p.guild_id, p.channel_id, p.message_id, p.mode,
                      p.name AS panel_name
               FROM reaction_roles_items i
               JOIN reaction_roles_panels p ON i.panel_id = p.id
               WHERE p.id = ? AND i.id = ? AND p.guild_id = ?
                 AND p.channel_id = ? AND p.message_id = ? AND p.mode = 'buttons'""",
            (panel_id, item_id, guild_id, channel_id, message_id),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None


async def async_get_reaction_role_item(message_id: str, emoji: str) -> Optional[str]:
    """Returns the role_id if the reaction matches a configured reaction role item."""
    async with _connect_async() as db:
        async with db.execute(
            """SELECT i.role_id 
               FROM reaction_roles_items i
               JOIN reaction_roles_panels p ON i.panel_id = p.id
               WHERE p.message_id = ? AND i.emoji = ? AND p.mode = 'reaction'""",
            (message_id, emoji)
        ) as cur:
            row = await cur.fetchone()
            if row:
                return row[0]
    return None
