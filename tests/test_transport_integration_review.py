"""Owned-loopback integration checks; never contact a public destination."""
import datetime
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import secure_http_transport as transport


@pytest.fixture
def owned_server(monkeypatch):
    servers = []
    seen = {"dns": [], "connect": [], "sni": [], "hosts": []}
    real_connect = socket.socket.connect
    real_dup = socket.socket.dup
    sockets = []
    controls = []

    def duplicate(sock):
        control = real_dup(sock)
        controls.append(control)
        return control

    def dns(host, port, **kwargs):
        seen["dns"].append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def connect(sock, address):
        assert address[0] == "93.184.216.34"
        assert address[1] in [s.server_port for s in servers]
        seen["connect"].append(address)
        sockets.append(sock)
        return real_connect(sock, ("127.0.0.1", address[1]))

    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "dup", duplicate)

    def start(mode="normal", tls=None):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["hosts"].append(self.headers["Host"])
                try:
                    if mode == "headers":
                        for octet in b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\n":
                            self.connection.sendall(bytes([octet]))
                            time.sleep(0.03)
                        return
                    self.send_response(302 if mode == "redirect" else 200)
                    self.send_header("Content-Type", "text/plain")
                    if mode == "redirect":
                        self.send_header("Location", "/again")
                    if mode == "truncated":
                        self.send_header("Content-Length", "100")
                    self.end_headers()
                    if mode == "body":
                        for _ in range(30):
                            self.wfile.write(b"x")
                            self.wfile.flush()
                            time.sleep(0.03)
                    else:
                        self.wfile.write(b"owned")
                except (OSError, ssl.SSLError):
                    pass
            def log_message(self, format, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        servers.append(server)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server.server_port

    yield start, seen
    for server in servers:
        server.shutdown()
        server.server_close()
    assert all(sock.fileno() == -1 for sock in sockets + controls)


@pytest.fixture
def local_tls(tmp_path, monkeypatch, owned_server):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "public.audit.invalid")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("public.audit.invalid")]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = tmp_path / "owned-cert.pem", tmp_path / "owned-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    server_context.set_servername_callback(lambda sock, name, ctx: owned_server[1]["sni"].append(name))
    client_context = ssl.create_default_context(cafile=str(cert_path))
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda: client_context)
    return server_context


def test_real_tls_handshake_validates_original_hostname(owned_server, local_tls):
    start, seen = owned_server
    port = start(tls=local_tls)
    assert transport.fetch_public_bytes(f"https://public.audit.invalid:{port}/") == (b"owned", "text/plain")
    assert seen["sni"] == ["public.audit.invalid"]
    assert seen["hosts"] == [f"public.audit.invalid:{port}"]
    assert seen["dns"] == ["public.audit.invalid"]
    assert seen["connect"] == [("93.184.216.34", port)]


def test_real_tls_rejects_hostname_mismatch(owned_server, local_tls):
    port = owned_server[0](tls=local_tls)
    assert transport.fetch_public_bytes(f"https://wrong.audit.invalid:{port}/") is None
    assert owned_server[1]["hosts"] == []


@pytest.mark.parametrize("mode", ["headers", "body"])
def test_total_deadline_stops_slow_trickle(owned_server, mode):
    port = owned_server[0](mode=mode)
    started = time.monotonic()
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/", timeout=0.15) is None
    assert time.monotonic() - started < 0.5


@pytest.mark.parametrize("mode", ["headers", "body"])
def test_tls_total_deadline_stops_slow_trickle(owned_server, local_tls, mode):
    port = owned_server[0](mode=mode, tls=local_tls)
    started = time.monotonic()
    assert transport.fetch_public_bytes(f"https://public.audit.invalid:{port}/", timeout=0.15) is None
    assert time.monotonic() - started < 0.5


def test_truncated_content_length_fails_closed(owned_server):
    port = owned_server[0](mode="truncated")
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/") is None


def test_redirect_cap_and_slot_cleanup(owned_server):
    start, seen = owned_server
    port = start(mode="redirect")
    for _ in range(6):
        assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/") is None
    assert len(seen["connect"]) == 24
    assert len(seen["dns"]) == 24
    port = start()
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/", max_bytes=5) == (b"owned", "text/plain")
    assert transport.fetch_public_bytes(f"http://public.audit.invalid:{port}/", max_bytes=4) is None


def test_real_tls_rejects_untrusted_certificate(owned_server, local_tls, monkeypatch):
    monkeypatch.setattr(ssl, "_create_default_https_context", ssl.create_default_context)
    port = owned_server[0](tls=local_tls)
    assert transport.fetch_public_bytes(f"https://public.audit.invalid:{port}/") is None
    assert owned_server[1]["hosts"] == []
