"""Tests cho provider Mèo AI (meoai.top) ở backend ai_manager + ai_catalog."""
import asyncio
import json


import ai_manager as module
import ai_catalog


def _mgr():
    return module.AIProviderManager()


# ─── Routing chain ────────────────────────────────────────────────────────────

def test_provider_chains_include_meoai():
    mgr = _mgr()
    assert mgr._get_provider_chain("meoai", "x") == ["meoai", "groq", "openrouter", "gemini"]
    assert mgr._get_provider_chain("gemini", "x") == ["gemini", "groq", "openrouter", "meoai"]
    assert mgr._get_provider_chain("groq", "x") == ["groq", "openrouter", "meoai", "gemini"]
    assert mgr._get_provider_chain("openrouter", "x") == ["openrouter", "groq", "meoai", "gemini"]
    assert mgr._get_provider_chain("auto", "groq/compound") == ["groq", "openrouter", "meoai", "gemini"]
    assert mgr._get_provider_chain("auto", "nvidia/x:free") == ["openrouter", "groq", "meoai", "gemini"]
    assert mgr._get_provider_chain("auto", "gemini-3.6-flash")[-1] == "gemini"


def test_allowed_hosts_has_meoai():
    assert "api.meoai.top" in module.ALLOWED_HOSTS


# ─── load_pools ───────────────────────────────────────────────────────────────

def test_load_pools_reads_meoai_and_binding(monkeypatch):
    import database
    import config

    settings = {
        "meoai_api_keys": "meokey_aaaa1111\nmeokey_bbbb2222",
        "global_ai_provider": "auto",
        "global_ai_model": "openai/gpt-6.2-sol",
        "global_ai_model_binding": json.dumps({"model": "openai/gpt-6.2-sol", "provider": "meoai"}),
    }
    monkeypatch.setattr(database, "get_global_setting", lambda k, d="": settings.get(k, d))
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")

    pools = _mgr().load_pools()
    assert pools["meoai_keys"] == ["meokey_aaaa1111", "meokey_bbbb2222"]
    assert pools["model_provider"] == "meoai"


# ─── _call_meoai_sync ─────────────────────────────────────────────────────────

def test_call_meoai_sync_success(monkeypatch):
    mgr = _mgr()
    calls = []

    class Resp:
        status_code = 200

        def json(self):
            return {"model": "deepseek/deepseek-v4.1-flash-1214",
                    "choices": [{"message": {"content": " Xin chào "}}]}

    def fake_post(url, headers=None, json=None, timeout=None, allow_redirects=None):
        calls.append((url, headers, json))
        return Resp()

    monkeypatch.setattr(module.requests, "post", fake_post)
    out = mgr._call_meoai_sync("meokey_aaaa1111", "Hi", "sys", model="deepseek/deepseek-v4.1-flash-1214", exact_model=True)
    assert out[0] is True and out[1] == "Xin chào"
    url, headers, body = calls[0]
    assert url == "https://api.meoai.top/v1/chat/completions"
    assert headers["Authorization"] == "Bearer meokey_aaaa1111"
    assert body["model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert body["messages"][0] == {"role": "system", "content": "sys"}


def test_call_meoai_sync_429_sets_cooldown_and_401_breaks(monkeypatch):
    mgr = _mgr()
    calls = []

    class R429:
        status_code = 429
        def json(self):
            return {}

    class R401:
        status_code = 401
        def json(self):
            return {}

    monkeypatch.setattr(module.requests, "post", lambda *a, **k: (calls.append(1), R429())[1])
    ok, res = mgr._call_meoai_sync("meokey_429", "Hi")
    assert (ok, res) == (False, "RATE_LIMIT_429")
    assert mgr.is_in_cooldown("meokey_429")

    calls.clear()
    monkeypatch.setattr(module.requests, "post", lambda *a, **k: (calls.append(1), R401())[1])
    ok, res = mgr._call_meoai_sync("meokey_401", "Hi")
    assert ok is False and "401" in res
    assert len(calls) == 1  # 401 dừng luôn, không thử model kế tiếp


# ─── _call_meoai_async ────────────────────────────────────────────────────────

class _AsyncResp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._payload = payload or {}

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, resp):
        self.resp = resp
        self.posts = []

    def post(self, url, headers=None, json=None, timeout=None, allow_redirects=None):
        self.posts.append((url, headers, json))
        return self.resp


def test_call_meoai_async_success(monkeypatch):
    mgr = _mgr()
    sess = _Session(_AsyncResp(200, {"model": "openai/gpt-6.2-sol",
                                     "choices": [{"message": {"content": "pong"}}]}))
    res = asyncio.run(mgr._call_meoai_async(sess, "meokey_aaaa1111", "ping", "sys", model="openai/gpt-6.2-sol", exact_model=True))
    assert res[0] is True and res[1] == "pong"
    url, headers, body = sess.posts[0]
    assert url == "https://api.meoai.top/v1/chat/completions"
    assert headers["Authorization"] == "Bearer meokey_aaaa1111"
    assert body["model"] == "openai/gpt-6.2-sol"


def test_call_meoai_async_vision_payload(monkeypatch):
    mgr = _mgr()
    monkeypatch.setattr(module, "is_safe_image_url", lambda u: True)
    sess = _Session(_AsyncResp(200, {"model": "openai/gpt-6.2-sol",
                                     "choices": [{"message": {"content": "ảnh"}}]}))
    res = asyncio.run(mgr._call_meoai_async(sess, "k", "mô tả", "", image_url="https://cdn.discordapp.com/x.png", model="openai/gpt-6.2-sol", exact_model=True))
    assert res[0] is True
    content = sess.posts[0][2]["messages"][-1]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["image_url"]["url"] == "https://cdn.discordapp.com/x.png"

    # URL ảnh không an toàn → chặn SSRF
    monkeypatch.setattr(module, "is_safe_image_url", lambda u: False)
    sess2 = _Session(_AsyncResp(200, {}))
    assert asyncio.run(mgr._call_meoai_async(sess2, "k", "x", image_url="http://127.0.0.1/a.png")) == (False, "IMAGE_SSRF_BLOCKED")
    assert sess2.posts == []


# ─── Routers ──────────────────────────────────────────────────────────────────

def test_call_ai_sync_routing_meoai_uses_meoai_pool(monkeypatch):
    mgr = _mgr()
    monkeypatch.setattr(mgr, "load_pools", lambda: {
        "routing_mode": "meoai", "model": "deepseek/deepseek-v4.1-flash-1214",
        "model_provider": "meoai", "gemini_keys": [], "groq_keys": [], "openrouter_keys": [],
        "meoai_keys": ["meokey_aaaa1111"],
    })
    monkeypatch.setattr(module, "ai_logger", None)
    seen = []

    def fake_meoai(key, prompt, system_instruction="", **kw):
        seen.append((key, kw.get("model"), kw.get("exact_model")))
        return module.ProviderResult(True, "ok", "deepseek/deepseek-v4.1-flash-1214", unpack_model=True)

    monkeypatch.setattr(mgr, "_call_meoai_sync", fake_meoai)
    res = mgr.call_ai_sync("hi")
    assert res[0] is True
    assert seen == [("meokey_aaaa1111", "deepseek/deepseek-v4.1-flash-1214", True)]


def test_call_provider_async_meoai(monkeypatch):
    mgr = _mgr()
    monkeypatch.setattr(mgr, "load_pools", lambda: {
        "routing_mode": "auto", "model": "openai/gpt-6.2-sol", "model_provider": "meoai",
        "gemini_keys": [], "groq_keys": [], "openrouter_keys": [], "meoai_keys": ["meokey_aaaa1111"],
    })
    monkeypatch.setattr(module, "aiohttp", module.aiohttp)
    called = {}

    async def fake_meoai(session, key, prompt, si="", image_url=None, **kw):
        called["args"] = (key, prompt, kw)
        return module.ProviderResult(True, "xong", "openai/gpt-6.2-sol", unpack_model=True)

    monkeypatch.setattr(mgr, "_call_meoai_async", fake_meoai)

    class _DummySession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(module.aiohttp, "ClientSession", lambda *a, **k: _DummySession())
    res = asyncio.run(mgr.call_provider_async("meoai", "meokey_aaaa1111", "hi", preferred_model="openai/gpt-6.2-sol"))
    assert res[0] is True and called["args"][0] == "meokey_aaaa1111"
    assert called["args"][2].get("exact_model") is True


# ─── Diagnostics ──────────────────────────────────────────────────────────────

def test_test_single_key_meoai_provider_arg(monkeypatch):
    mgr = _mgr()
    called = {}

    def fake_meoai(key, prompt, system_instruction="", **kw):
        called["model"] = kw.get("model")
        return module.ProviderResult(True, "PONG", kw.get("model"), unpack_model=True)

    monkeypatch.setattr(mgr, "_call_meoai_sync", fake_meoai)
    res = mgr.test_single_key("meokey_unknown_prefix", provider="meoai")
    assert res["ok"] is True
    assert res["provider"] == "Mèo AI (meoai.top)"
    assert res["model"] == module.MEOAI_MODELS[0]
    assert module.classify_key("meokey_unknown_prefix") == "gemini"  # hành vi cũ giữ nguyên


def test_test_all_pools_passes_meoai_provider(monkeypatch):
    mgr = _mgr()
    seen = []

    def fake_test(key, target_model="", provider=""):
        seen.append((key, provider))
        return {"ok": True, "provider": provider or "x"}

    monkeypatch.setattr(mgr, "test_single_key", fake_test)
    out = mgr.test_all_pools(["AIza-unit"], [], [], meoai_keys=["meokey_unit"])
    assert out and len(out) == 2
    assert ("meokey_unit", "meoai") in seen
    assert ("AIza-unit", "") in seen


# ─── ai_catalog ───────────────────────────────────────────────────────────────

def test_catalog_meoai_parse_and_fetch(monkeypatch):
    ai_catalog.reset_catalog_cache()

    class Resp:
        status_code = 200
        def json(self):
            return {"data": [{"id": "deepseek/deepseek-v4.1-flash-1214",
                              "name": "DeepSeek V4.1 Flash",
                              "context_length": 65536}]}
        def close(self):
            pass

    def fake_get(url, headers, timeout, params=None):
        assert url == "https://api.meoai.top/v1/models"
        assert headers["Authorization"] == "Bearer meokey_unit"
        return Resp()

    out = ai_catalog._fetch_provider("meoai", ["meokey_unit"], 300, 3600, fake_get, force=True)
    assert out["status"] == "ok" and out["count"] == 1
    m = out["models"][0]
    assert m["id"] == "deepseek/deepseek-v4.1-flash-1214"
    assert m["provider"] == "meoai"
    assert m["name"] == "DeepSeek V4.1 Flash"
    assert m["context_window"] == 65536


def test_catalog_get_ai_catalog_includes_meoai(monkeypatch):
    ai_catalog.reset_catalog_cache()
    pools = {"gemini_keys": [], "groq_keys": [], "openrouter_keys": [], "meoai_keys": ["meokey_unit"], "model": "x"}
    monkeypatch.setattr(ai_catalog._ai_manager, "load_pools", lambda: pools)

    class Resp:
        status_code = 200
        def __init__(self, payload):
            self.payload = payload
        def json(self):
            return self.payload
        def close(self):
            pass

    def fake_get(url, headers, timeout, params=None):
        return Resp({"data": [{"id": "openai/gpt-6.2-sol", "name": "GPT 6.2 Sol"}]})

    data = ai_catalog.get_ai_catalog(force=True, http_get=fake_get)
    assert "meoai" in data["providers"]
    assert data["providers"]["meoai"]["status"] == "ok"
    assert data["providers"]["meoai"]["models"][0]["id"] == "openai/gpt-6.2-sol"
