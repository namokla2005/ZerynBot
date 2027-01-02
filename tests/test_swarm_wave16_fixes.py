"""Regression tests for backlog fixes (wave 16)."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import discord

ROOT = Path(__file__).resolve().parent.parent


def test_apply_hard_gate_saves_snapshot_before_changes_permissions(temp_db, monkeypatch):
    from cogs import verify as vf

    events = []

    async def fake_upsert(guild_id, **kwargs):
        events.append(("upsert", guild_id, json.loads(kwargs["saved_overrides"])))

    monkeypatch.setattr(vf, "async_upsert_verify_settings", fake_upsert)

    class Ch:
        def __init__(self, cid):
            self.id = cid
            self.name = f"c{cid}"

        def overwrites_for(self, role):
            return discord.PermissionOverwrite(view_channel=True)

        async def set_permissions(self, role, overwrite=None, reason=None):
            events.append(("perm", self.id))

    guild = SimpleNamespace(id=123, channels=[Ch(10), Ch(11)])
    ctx = SimpleNamespace(guild=guild)

    snaps, errors = asyncio.run(
        vf.Verify._apply_hard_gate(object.__new__(vf.Verify), ctx, SimpleNamespace(id=777), Ch(10))
    )

    assert errors == 0 and len(snaps) == 2
    # Toàn bộ snapshot được ghi 1 lần TRƯỚC khi bất kỳ kênh nào bị đổi quyền.
    assert [e[0] for e in events] == ["upsert", "perm", "perm"]
    assert len(events[0][2]) == 2


def test_server_builder_engine_temp_id_and_sync_fixes_present():
    src = (ROOT / "bot/server_builder_engine.py").read_text(encoding="utf-8")
    assert 'f"ch_tmp_{parent_temp_id or parent_real_id or \'root\'}_{ch_idx}"' in src
    assert "if (sync_perms and (parent_real_id is not None or parent_temp_id is not None))" in src


def test_music_autoplay_respects_queue():
    src = (ROOT / "bot/music/player.py").read_text(encoding="utf-8")
    assert "or bool(self.queue)" in src
    assert "Ưu tiên hàng chờ" in src or "ưu tiên hàng chờ" in src


def test_ai_catalog_invalid_payload_tries_next_key_and_stale(monkeypatch):
    import ai_catalog as cat

    calls = {"n": 0}

    class Resp:
        status_code = 200
        def json(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("bad json")
            return {"data": [{"id": "m1", "name": "Model 1"}]}
        def close(self):
            pass

    def fake_get(url, headers, timeout):
        return Resp()

    out = cat._fetch_provider(
        "openrouter", ["k1", "k2"], cache_ttl=60, stale_max=600, http_get=fake_get, force=True
    )
    assert out["status"] == "ok"
    assert out["count"] >= 1


def test_i18n_migrate_placeholder_handles_conversion():
    from scripts import i18n_migrate as m

    assert m.PH_RE.findall("{value!r} {x:.2f} {name}") == ["value", "x", "name"]


def test_i18n_migrate_function_scopes_nested(tmp_path):
    from scripts import i18n_migrate as m

    f = tmp_path / "mod.py"
    f.write_text(
        "def outer():\n"
        "    x = 1\n"
        "    def inner():\n"
        "        y = 2\n"
        "        return y\n"
        "    return x\n",
        encoding="utf-8",
    )
    scopes = m.function_scopes(f)
    assert scopes[2]["name"] == "outer"
    assert scopes[4]["name"] == "inner"


def test_i18n_apply_plan_writes_nothing_when_translation_missing(tmp_path, monkeypatch):
    from scripts import i18n_migrate as m

    code = tmp_path / "mod.py"
    code.write_text("x = 'Hello'\n", encoding="utf-8")
    loc = tmp_path / "locales"
    loc.mkdir()
    for lang in m.LANGS:
        (loc / f"{lang}.json").write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "LOCALES_DIR", loc)
    monkeypatch.setattr(m, "GLOSSARY_PATH", tmp_path / "glossary.json")

    plan = SimpleNamespace(
        rel="mod.py",
        edits=[{"start": 0, "end": 0, "replace": "", "key": "k", "line": 1, "old": ""}],
        keys={"k": ("Hello", set())},
        text_to_key={},
    )

    problems = m.apply_plan(plan, translations={})

    assert problems, "missing translations must be reported"
    assert code.read_text(encoding="utf-8") == "x = 'Hello'\n"
    assert (loc / "vi.json").read_text(encoding="utf-8") == "{}\n"


def test_embed_builder_preview_marks_inline_fields():
    src = (ROOT / "dashboard/static/js/embed_builder.js").read_text(encoding="utf-8")
    assert "preview-field-inline" in src
    html = (ROOT / "dashboard/templates/embeds.html").read_text(encoding="utf-8")
    assert "js/embed_builder.js') }}?v=15.0" in html
