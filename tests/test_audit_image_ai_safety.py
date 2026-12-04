"""Offline regressions for pinned public downloads and image previews."""
import asyncio
import io
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from dashboard import auth


def test_rebinding_never_reaches_loopback():
    hits = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"unsafe")
        def log_message(self, format, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    calls = []
    original = socket.getaddrinfo
    def dns(host, port, *args, **kwargs):
        if host == "rebinding.audit.invalid":
            ip = "93.184.216.34" if not calls else "127.0.0.1"
            calls.append(ip)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, int(port)))]
        return original(host, port, *args, **kwargs)
    try:
        auth._DNS_CACHE.clear()
        with patch.object(socket, "getaddrinfo", side_effect=dns), patch.dict("os.environ", {"NO_PROXY": "*"}):
            result = auth.safe_download_image(f"http://rebinding.audit.invalid:{server.server_port}/image", timeout=0.2)
        assert hits == []
        assert result is None
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_article_rejects_oversize_before_text_or_parser(monkeypatch):
    from cogs import ai
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    calls = []
    class Response:
        status = 200
        headers = {"Content-Type": "text/html", "Content-Length": str(8 * 1024 * 1024)}
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def text(self):
            calls.append("unbounded text")
            return "<html>" + "a" * (8 * 1024 * 1024) + "</html>"
    monkeypatch.setattr(ai, "is_safe_http_url", lambda url: True)
    monkeypatch.setattr(ai, "_get_ai_session", AsyncMock(return_value=SimpleNamespace(get=lambda *a, **k: Response())))
    monkeypatch.setattr("secure_http_transport.async_fetch_public_bytes", AsyncMock(return_value=None))
    result = asyncio.run(ai._fetch_url_article_content("https://article.audit.invalid"))
    assert calls == []
    assert result is None


def test_preview_auth_and_verified_raster(monkeypatch):
    from flask import Flask
    from dashboard import api
    from PIL import Image
    app = Flask(__name__)
    app.secret_key = "isolated-test"
    app.register_blueprint(api.api)
    client = app.test_client()
    url = "/api/guild/123/embed-image-preview?url=https://images.audit.invalid/a"
    assert client.get(url).status_code == 401
    checked = []
    monkeypatch.setattr(api, "_require_guild_access", lambda gid: checked.append(gid))
    image = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(image, format="PNG")
    monkeypatch.setattr(auth, "safe_download_image", lambda *a, **k: image.getvalue())
    response = client.get(url)
    assert response.status_code == 200
    assert checked == ["123"]
    assert response.mimetype == "image/png"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    Image.open(io.BytesIO(response.data)).verify()
    monkeypatch.setattr(auth, "safe_download_image", lambda *a, **k: b"<svg onload=alert(1)></svg>")
    assert client.get(url).status_code == 400


def test_docs_fallback_is_existing_brand_asset():
    template = (Path(__file__).parents[1] / "dashboard/templates/docs.html").read_text(encoding="utf-8")
    assert "default_avatar.png" not in template
    assert "session.get('avatar')" in template
    assert "img/logo_v3.png" in template


def test_embed_images_use_same_origin_proxy():
    source = (Path(__file__).parents[1] / "dashboard/static/js/embed_builder.js").read_text(encoding="utf-8")
    assert "embed-image-preview?url=" in source
    assert "prevThumb.src = thumbnail" not in source
    assert "prevImg.src = image" not in source
    assert "iconEl.src = footerIcon" not in source
    assert "700" in source


import pytest


@pytest.fixture
def transport_server(monkeypatch):
    """Route only the validated numeric test IP to our controlled loopback."""
    import secure_http_transport as transport
    seen = {"connect": [], "dns": [], "host": [], "closed": []}
    payload = {"body": b"<html>hello world</html>", "headers": {"Content-Type": "text/html"}, "status": 200}
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"].append(self.headers["Host"])
            self.send_response(payload["status"])
            for key, value in payload["headers"].items(): self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload["body"])
        def log_message(self, format, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    real_connect = socket.socket.connect
    def connect(sock, address):
        if address[0] in ("127.0.0.1", "::1"):
            return real_connect(sock, address)  # asyncio socketpair, not a downloader.
        seen["connect"].append(address)
        assert address[0] in ("93.184.216.34", "2606:4700::1111")
        # Test-only redirection of the pinned public address; no real WAN I/O.
        return real_connect(sock, ("127.0.0.1", server.server_port))
    def dns(host, port, **kwargs):
        seen["dns"].append(host)
        ip = "127.0.0.1" if host == "private.audit.invalid" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    try:
        yield transport, payload, seen, server.server_port
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_pinned_get_preserves_host_ignores_environment_proxy(transport_server, monkeypatch):
    transport, payload, seen, port = transport_server
    monkeypatch.setenv("HTTP_PROXY", "http://private.audit.invalid:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://private.audit.invalid:9999")
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/x") == (payload["body"], "text/html")
    assert seen["dns"] == ["public.audit.invalid"]
    assert seen["connect"] == [("93.184.216.34", port)]
    assert seen["host"] == [f"public.audit.invalid:{port}"]


def test_https_retains_default_certificate_verification_and_sni(transport_server, monkeypatch):
    import ssl
    transport, payload, seen, port = transport_server
    names = []
    def wrap_socket(context, sock, server_hostname=None, **kwargs):
        assert context.check_hostname
        assert context.verify_mode == ssl.CERT_REQUIRED
        names.append(server_hostname)
        return sock  # No TLS peer/network: verify standard-library wiring only.
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap_socket)
    assert transport.fetch_public_bytes(f"https://public.audit.invalid:{port}/x") is not None
    assert names == ["public.audit.invalid"]
    assert seen["host"] == [f"public.audit.invalid:{port}"]


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1", "200::1", "::ffff:224.0.0.1"])
def test_rejects_nonpublic_and_transition_dns(ip, monkeypatch):
    import secure_http_transport as transport
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 80))])
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Must reject before connect"))
    assert transport.fetch_public_bytes("http://unsafe.audit.invalid/") is None


def test_mixed_dns_answer_fails_closed(monkeypatch):
    import secure_http_transport as transport
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80)) for ip in ["93.184.216.34", "127.0.0.1"]])
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("Mixed answer must not connect"))
    assert transport.fetch_public_bytes("http://mixed.audit.invalid/") is None


def test_redirect_revalidates_before_connecting(transport_server):
    transport, payload, seen, port = transport_server
    payload.update(status=302, headers={"Location": f"http://private.audit.invalid:{port}/secret"})
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/redirect") is None
    assert len(seen["connect"]) == 1
    assert seen["dns"] == ["public.audit.invalid", "private.audit.invalid"]


@pytest.mark.parametrize("headers,body", [
    ({"Content-Length": "8388608"}, b"a"),
    ({}, b"a" * 1025),
    ({"Content-Encoding": "gzip"}, b"compressed"),
    ({"Content-Encoding": "br"}, b"compressed"),
    ({"Content-Length": "invalid"}, b"a"),
    ({"Content-Type": "image/svg+xml"}, b"<svg/>"),
])
def test_stream_limit_encoding_and_type_rejected_before_decode(transport_server, headers, body):
    transport, payload, seen, port = transport_server
    payload.update(headers={"Content-Type": "text/html", **headers}, body=body)
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/big", max_bytes=1024, content_types={"text/html"}) is None


def test_async_downloader_uses_same_pinned_transport(transport_server):
    transport, payload, seen, port = transport_server
    assert asyncio.run(auth.async_safe_download_image(f"http://public.audit.invalid:{port}/img")) == payload["body"]
    assert seen["connect"] == [("93.184.216.34", port)]


def test_article_positive_bounded_transport(monkeypatch):
    from cogs import ai
    from unittest.mock import AsyncMock
    fetch = AsyncMock(return_value=(b"<html><script>ignore</script><p>Hello world</p></html>", "text/html"))
    monkeypatch.setattr("secure_http_transport.async_fetch_public_bytes", fetch)
    assert asyncio.run(ai._fetch_url_article_content("https://article.audit.invalid", max_chars=5)) == "Hello"
    assert fetch.call_args.kwargs["max_bytes"] == 1024 * 1024


def test_article_real_stream_rejects_before_parser(transport_server, monkeypatch):
    from cogs import ai
    transport, payload, seen, port = transport_server
    payload.update(body=b"<html>" + b"a" * (1024 * 1024 + 1))
    monkeypatch.setattr(ai, "CleanTextParser", lambda: pytest.fail("Oversize must not reach parser"))
    assert asyncio.run(ai._fetch_url_article_content(f"http://public.audit.invalid:{port}/big")) is None


def test_redirect_hop_limit_closes_connections(transport_server):
    transport, payload, seen, port = transport_server
    payload.update(status=302, headers={"Location": "/again"})
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/again") is None
    assert len(seen["connect"]) == 4


def test_public_ipv6_is_pinned_without_second_dns(monkeypatch):
    import secure_http_transport as transport
    calls = []
    class Socket:
        def settimeout(self, timeout): pass
        def connect(self, address):
            calls.append(address)
            raise OSError("Stop before real network")
        def close(self): pass
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700::1111", 80, 0, 0))])
    monkeypatch.setattr(socket, "socket", lambda *a: Socket())
    assert transport.fetch_public_bytes("http://v6.audit.invalid/") is None
    assert calls == [("2606:4700::1111", 80, 0, 0)]


def test_preview_rate_limit_is_enforced(monkeypatch):
    from flask import Flask
    from dashboard import api
    from dashboard.extensions import limiter
    app = Flask("preview-limiter-audit")
    app.secret_key = "isolated-limiter-test"
    app.config.update(RATELIMIT_STORAGE_URI="memory://", RATELIMIT_DEFAULT=[])
    old = limiter.enabled
    limiter.enabled = True
    limiter.init_app(app)
    app.register_blueprint(api.api)
    monkeypatch.setattr(api, "_require_guild_access", lambda gid: None)
    monkeypatch.setattr(auth, "safe_download_image", lambda *a, **k: None)
    try:
        limiter.reset()
        client = app.test_client()
        url = "/api/guild/123/embed-image-preview?url=https://public.audit.invalid/a"
        assert [client.get(url).status_code for _ in range(120)] == [400] * 120
        assert client.get(url).status_code == 429
    finally:
        limiter.reset()
        limiter.enabled = old


def test_preview_js_debounce_same_origin_and_visible_errors():
    import shutil
    import subprocess
    import json
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    source = (Path(__file__).parents[1] / "dashboard/static/js/embed_builder.js").read_text(encoding="utf-8")
    prefix = source.split("// ─── Update preview in real time")[0]
    harness = r"""
const assert = require('assert');
let pending, delay;
const error = {hidden: true};
const document = {getElementById: (id) => id === 'embed-builder' ? {dataset: {guild: '123'}} : error};
const setTimeout = (callback, ms) => { pending = callback; delay = ms; return 1; };
const clearTimeout = () => {};
""" + prefix + r"""
const image = {id:'prev-image',dataset:{},style:{},removeAttribute:()=>{}};
setPreviewImage(image, 'https://outside.audit.invalid/image.png');
assert.strictEqual(delay, 700);
assert.strictEqual(image.src, undefined);
pending();
assert.ok(image.src.startsWith('/api/guild/123/embed-image-preview?url='));
assert.strictEqual(image.style.display, 'none');
image.onload();
assert.strictEqual(image.style.display, 'block');
image.onerror();
assert.strictEqual(error.hidden, false);
setPreviewImage(image, '');
assert.strictEqual(image.style.display, 'none');
assert.strictEqual(error.hidden, true);
"""
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
