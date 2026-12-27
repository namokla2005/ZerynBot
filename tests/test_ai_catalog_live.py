"""Regression tests for the owner-facing live model catalogue."""


def test_cached_catalog_does_not_expose_internal_cache_keys():
    import ai_catalog

    class Response:
        status_code = 200

        def json(self):
            return {"data": [{"id": "example/model"}]}

    ai_catalog.reset_catalog_cache()
    try:
        first = ai_catalog._fetch_provider("groq", ["fake-test-key"], 300, 3600, lambda *args, **kwargs: Response())
        cached = ai_catalog._fetch_provider("groq", ["fake-test-key"], 300, 3600, lambda *args, **kwargs: Response())
        assert first["models"][0]["id"] == "example/model"
        assert cached["source"] == "cache"
        assert "fingerprint" not in cached
        assert "expires_at" not in cached
        assert "fake-test-key" not in str(cached)
    finally:
        ai_catalog.reset_catalog_cache()


def test_forced_catalog_refresh_bypasses_fresh_cache():
    import ai_catalog
    calls = []
    class Response:
        status_code = 200
        def json(self):
            return {'data': [{'id': f'model-{len(calls)}'}]}
    def get(*args, **kwargs):
        calls.append(1)
        return Response()
    ai_catalog.reset_catalog_cache()
    try:
        first = ai_catalog._fetch_provider('groq', ['fake-key'], 300, 3600, get)
        second = ai_catalog._fetch_provider('groq', ['fake-key'], 300, 3600, get, force=True)
        assert first['models'][0]['id'] == 'model-1'
        assert second['models'][0]['id'] == 'model-2'
        assert len(calls) == 2
    finally:
        ai_catalog.reset_catalog_cache()


def test_gemini_catalog_excludes_models_without_content_generation():
    import ai_catalog

    models = ai_catalog._parse_payload("gemini", {"models": [
        {"name": "models/gemini-chat", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/embedding-only", "supportedGenerationMethods": ["embedContent"]},
    ]})
    assert [item["id"] for item in models] == ["gemini-chat"]


def test_catalog_endpoint_requires_owner_and_does_not_cache(client, monkeypatch):
    import config
    import ai_catalog
    from conftest import MOCK_USER_ID, login

    monkeypatch.setattr(ai_catalog, "get_ai_catalog", lambda: {"ok": True, "providers": {}})
    assert client.get("/api/admin/ai/models").status_code == 302
    login(client)
    monkeypatch.setattr(config, "BOT_OWNER_ID", "different-owner")
    assert client.get("/api/admin/ai/models").status_code == 302
    monkeypatch.setattr(config, "BOT_OWNER_ID", str(MOCK_USER_ID))
    response = client.get("/api/admin/ai/models")
    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    assert "no-store" in response.headers["Cache-Control"]


def test_selected_model_provider_is_saved_with_model(client, monkeypatch, temp_db):
    import config
    import database
    from conftest import MOCK_USER_ID, authed_client

    token = authed_client(client)
    monkeypatch.setattr(config, "BOT_OWNER_ID", str(MOCK_USER_ID))
    response = client.post('/admin/ai_key', data={
        '_csrf_token': token,
        'global_ai_provider': 'auto',
        'global_ai_model': 'anthropic/test-model',
        'global_ai_model_provider': 'openrouter',
    })
    assert response.status_code == 302
    assert database.get_global_setting('global_ai_model') == 'anthropic/test-model'
    assert database.get_global_setting('global_ai_model_provider') == 'openrouter'


def test_dynamic_openrouter_model_is_called_on_its_selected_provider(monkeypatch):
    import ai_manager
    mgr = ai_manager.AIProviderManager()
    monkeypatch.setattr(mgr, 'load_pools', lambda: {
        'routing_mode': 'auto', 'model': 'anthropic/test-model',
        'model_provider': 'openrouter', 'gemini_keys': [],
        'groq_keys': ['fake-groq'], 'openrouter_keys': ['fake-openrouter'],
    })
    monkeypatch.setattr(ai_manager, 'ai_logger', None)
    calls = []

    class Response:
        status_code = 200
        def json(self):
            return {'choices': [{'message': {'content': 'ok'}}]}

    def post(url, **kwargs):
        calls.append((url, kwargs['json']['model']))
        return Response()

    monkeypatch.setattr(ai_manager.requests, 'post', post)
    result = mgr.call_ai_sync('hello')
    assert result[0] is True
    assert calls[0] == ('https://openrouter.ai/api/v1/chat/completions', 'anthropic/test-model')


async def test_async_dynamic_model_uses_selected_provider(monkeypatch):
    import ai_manager
    mgr = ai_manager.AIProviderManager()
    monkeypatch.setattr(mgr, 'load_pools', lambda: {
        'routing_mode': 'auto', 'model': 'shared/model',
        'model_provider': 'openrouter', 'gemini_keys': [],
        'groq_keys': ['fake-groq'], 'openrouter_keys': ['fake-router'],
    })
    monkeypatch.setattr(ai_manager, 'ai_logger', None)
    calls = []

    async def call(*args, **kwargs):
        calls.append(kwargs)
        return True, 'ok'

    monkeypatch.setattr(mgr, '_call_openrouter_async', call)
    result = await mgr.call_ai_async('hello')
    assert result[0] is True
    assert calls[0]['model'] == 'shared/model'
    assert calls[0]['exact_model'] is True


async def test_openrouter_async_exact_model_is_sent_verbatim():
    import ai_manager
    calls = []
    class Response:
        status = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return {'choices': [{'message': {'content': 'ok'}}]}
    class Session:
        def post(self, url, **kwargs):
            calls.append((url, kwargs['json']['model']))
            return Response()
    mgr = ai_manager.AIProviderManager()
    result = await mgr._call_openrouter_async(Session(), 'fake-key', 'hello', model='anthropic/model', exact_model=True)
    assert result[0] is True
    assert calls == [('https://openrouter.ai/api/v1/chat/completions', 'anthropic/model')]


async def test_guild_openrouter_key_respects_global_selected_model(monkeypatch):
    import ai_manager
    mgr = ai_manager.AIProviderManager()
    monkeypatch.setattr(mgr, 'load_pools', lambda: {
        'model': 'anthropic/model', 'model_provider': 'openrouter',
    })
    calls = []
    async def call(*args, **kwargs):
        calls.append(kwargs)
        return True, 'ok'
    monkeypatch.setattr(mgr, '_call_openrouter_async', call)
    result = await mgr.call_provider_async('openrouter', 'fake-key', 'hello', preferred_model='anthropic/model')
    assert result[0] is True
    assert calls[0]['model'] == 'anthropic/model'
    assert calls[0]['exact_model'] is True


def test_guild_key_ignores_binding_for_a_different_model(temp_db):
    import json
    import ai_manager
    import database
    database.set_global_setting('global_ai_model', 'new-model')
    database.set_global_setting('global_ai_model_provider', 'openrouter')
    database.set_global_setting('global_ai_model_binding', json.dumps({'model': 'old-model', 'provider': 'openrouter'}))
    assert ai_manager.AIProviderManager().load_pools()['model_provider'] == ''


async def test_direct_provider_uses_exact_model_for_selected_provider(monkeypatch):
    import ai_manager
    mgr = ai_manager.AIProviderManager()
    monkeypatch.setattr(mgr, 'load_pools', lambda: {
        'model': 'anthropic/model', 'model_provider': 'openrouter',
    })
    calls = []
    async def call(*args, **kwargs):
        calls.append(kwargs)
        return True, 'ok'
    monkeypatch.setattr(mgr, '_call_openrouter_async', call)
    result = await mgr.call_provider_async('openrouter', 'fake-key', 'hello', preferred_model='anthropic/model')
    assert result[0] is True
    assert calls[0]['model'] == 'anthropic/model'
    assert calls[0]['exact_model'] is True


def test_model_binding_is_ignored_if_it_belongs_to_another_model(temp_db):
    import json
    import ai_manager
    import database

    database.set_global_setting('global_ai_model', 'new-model')
    database.set_global_setting('global_ai_model_provider', 'openrouter')
    database.set_global_setting('global_ai_model_binding', json.dumps({'model': 'old-model', 'provider': 'openrouter'}))
    assert ai_manager.AIProviderManager().load_pools()['model_provider'] == ''
    database.set_global_setting('global_ai_model_binding', json.dumps({'model': 'new-model', 'provider': 'openrouter'}))
    assert ai_manager.AIProviderManager().load_pools()['model_provider'] == 'openrouter'


def test_catalog_rejects_oversized_response():
    import ai_catalog

    class TooLarge:
        def iter_content(self, chunk_size):
            yield b'x' * (ai_catalog.CATALOG_MAX_BYTES + 1)
        def close(self):
            pass

    import pytest
    with pytest.raises(ValueError):
        ai_catalog._read_payload(TooLarge())


def test_invalid_gemini_model_path_rejected_without_changing_settings(client, monkeypatch, temp_db):
    import config
    import database
    from conftest import MOCK_USER_ID, authed_client

    token = authed_client(client)
    monkeypatch.setattr(config, 'BOT_OWNER_ID', str(MOCK_USER_ID))
    database.set_global_setting('global_ai_model', 'existing-model')
    response = client.post('/admin/ai_key', data={
        '_csrf_token': token,
        'global_ai_model': '../not-a-model',
        'global_ai_model_provider': 'gemini',
    })
    assert response.status_code == 400
    assert database.get_global_setting('global_ai_model') == 'existing-model'


def test_live_catalog_isolates_provider_errors_and_hides_credentials(monkeypatch):
    import ai_catalog

    monkeypatch.setattr(ai_catalog._ai_manager, 'load_pools', lambda: {
        'groq_keys': ['fake-groq-key'], 'openrouter_keys': ['fake-router-key'],
        'gemini_keys': ['fake-gemini-key'],
    })
    class Response:
        def __init__(self, status, payload):
            self.status_code, self.payload = status, payload
        def json(self):
            return self.payload
    def get(url, headers, timeout, params=None):
        assert 'fake-' not in url
        if 'api.groq.com' in url:
            return Response(401, {})
        if 'openrouter.ai' in url:
            return Response(200, {'data': [{'id': 'sample/model', 'name': 'Sample'}]})
        return Response(200, {'models': [
            {'name': 'models/gemini-test', 'supportedGenerationMethods': ['generateContent']},
            {'name': 'models/embed-only', 'supportedGenerationMethods': ['embedContent']},
        ]})
    ai_catalog.reset_catalog_cache()
    try:
        data = ai_catalog.get_ai_catalog(http_get=get)
        assert data['providers']['groq']['error'] == 'unauthorized'
        assert data['providers']['openrouter']['models'][0]['id'] == 'sample/model'
        assert [x['id'] for x in data['providers']['gemini']['models']] == ['gemini-test']
        assert 'fake-' not in str(data)
    finally:
        ai_catalog.reset_catalog_cache()
