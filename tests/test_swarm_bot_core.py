"""Core regressions for invalid locale files."""
import json

import i18n as module


def test_non_object_locale_is_skipped_and_falls_back(tmp_path, monkeypatch):
    (tmp_path / "vi.json").write_text(json.dumps({"message": "fallback"}), encoding="utf-8")
    (tmp_path / "en.json").write_text("[]", encoding="utf-8")
    manager = object.__new__(module.I18nManager)
    manager.translations = {}
    manager.available_languages = {}
    monkeypatch.setattr(module, "LOCALES_DIR", str(tmp_path))

    manager._load()

    assert "en" not in manager.translations
    assert "en" not in manager.available_languages
    assert manager.translate("en", "message") == "fallback"
