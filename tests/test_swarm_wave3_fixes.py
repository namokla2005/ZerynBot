"""Regression: provider key testing must cope with ProviderResult 3-item unpacking."""
import asyncio

import pytest

import ai_manager as module


def _mgr():
    return module.AIProviderManager()


@pytest.mark.parametrize(
    ("key", "method"),
    [
        ("gsk_unit_test_key", "_call_groq_sync"),
        ("sk-or-unit-test-key", "_call_openrouter_sync"),
        ("AIza-unit-test-key", "_call_gemini_sync"),
    ],
)
def test_test_single_key_handles_three_part_provider_result(monkeypatch, key, method):
    mgr = _mgr()

    def fake(*args, **kwargs):
        return module.ProviderResult(True, "PONG", "actual-model", unpack_model=True)

    monkeypatch.setattr(mgr, method, fake)
    res = mgr.test_single_key(key)

    assert res["ok"] is True
    assert res["model"]


def test_test_all_pools_reports_working_keys_ok(monkeypatch):
    mgr = _mgr()

    def fake(*args, **kwargs):
        return module.ProviderResult(True, "PONG", "actual-model", unpack_model=True)

    for attr in ("_call_groq_sync", "_call_openrouter_sync", "_call_gemini_sync"):
        monkeypatch.setattr(mgr, attr, fake)

    results = mgr.test_all_pools(["AIza-unit-test-key"], ["gsk_unit_test_key"], ["sk-or-unit-test-key"])

    assert len(results) == 3
    assert all(r["ok"] is True for r in results)


def test_forced_routing_wins_over_model_binding(monkeypatch):
    mgr = _mgr()
    monkeypatch.setattr(mgr, "load_pools", lambda: {
        "routing_mode": "gemini",
        "model": "shared/model",
        "model_provider": "groq",
        "gemini_keys": ["gk-unit"],
        "groq_keys": ["gsk-unit"],
        "openrouter_keys": [],
    })
    monkeypatch.setattr(module, "ai_logger", None)
    calls = []

    def fake_gemini(*args, **kwargs):
        calls.append("gemini")
        return module.ProviderResult(True, "ok", "gemini-model", unpack_model=True)

    def fake_groq(*args, **kwargs):
        calls.append("groq")
        return module.ProviderResult(True, "ok", "groq-model", unpack_model=True)

    monkeypatch.setattr(mgr, "_call_gemini_sync", fake_gemini)
    monkeypatch.setattr(mgr, "_call_groq_sync", fake_groq)
    monkeypatch.setattr(mgr, "_call_openrouter_sync", fake_gemini)

    res = mgr.call_ai_sync("hi")

    assert res[0] is True
    assert calls == ["gemini"]


def test_read_limited_stream_handles_partial_chunks():
    class FakeStream:
        def __init__(self, chunks):
            self._chunks = list(chunks)

        async def read(self, n):
            return self._chunks.pop(0) if self._chunks else b""

    got = asyncio.run(module._read_limited_stream(FakeStream([b"ab", b"cd", b""]), 10))
    assert got == b"abcd"

    too_big = asyncio.run(module._read_limited_stream(FakeStream([b"abc", b"def", b""]), 5))
    assert too_big is None
