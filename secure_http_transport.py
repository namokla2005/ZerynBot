"""Bounded, proxy-free HTTP GETs pinned to freshly validated public DNS.

Never reuse a safety boolean as connection authorization. Every redirect gets
new validation; the socket uses a numeric sockaddr, while TLS SNI/certificate
verification and the HTTP Host header retain the original hostname.
"""
import asyncio
import http.client
import ipaddress
import socket
import threading
import time
from urllib.parse import urlsplit, urljoin

_SLOTS = threading.BoundedSemaphore(4)


def _target(url):
    if not isinstance(url, str) or len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise ValueError("Invalid URL")
    p = urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.username is not None or p.password is not None:
        raise ValueError("Invalid HTTP target")
    host = p.hostname.encode("idna").decode("ascii")
    if "%" in host or "\\" in host or host.endswith((".local", ".internal", ".lan")):
        raise ValueError("Invalid host")
    port = p.port or (443 if p.scheme == "https" else 80)
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not addresses:
        raise ValueError("Empty DNS result")
    for family, _, _, _, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if family not in (socket.AF_INET, socket.AF_INET6) or not ip.is_global or ip.is_reserved or ip.is_multicast or (mapped and (not mapped.is_global or mapped.is_multicast or mapped.is_reserved)):
            raise ValueError("Non-public destination")
        # Reject transition mechanisms whose embedded IPv4 may be private.
        if isinstance(ip, ipaddress.IPv6Address) and (ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96")):
            raise ValueError("IPv6 transition destination")
    return p, host, port, addresses[0]


def fetch_public_bytes(url, *, max_bytes=5 * 1024 * 1024, timeout=8.0, content_types=None):
    """Return (body, media type) or None. Reject compressed bodies, never decode.

    A nonblocking global slot bounds active sync calls and async worker threads.
    No requests Session, proxy environment, cookies or credential forwarding.
    """
    if max_bytes <= 0 or timeout <= 0 or not _SLOTS.acquire(blocking=False):
        return None
    deadline = time.monotonic() + timeout
    try:
        for hop in range(4):
            p, host, port, address = _target(url)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
            conn = cls(host, port, timeout=remaining)
            deadline_socket = None
            deadline_timer = None
            def pinned_socket(_address, timeout=None, source_address=None):
                nonlocal deadline_socket, deadline_timer
                family, socktype, proto, _, sockaddr = address
                sock = socket.socket(family, socktype, proto)
                try:
                    sock.settimeout(timeout)
                    sock.connect(sockaddr)
                    # A per-read timeout cannot stop trickled HTTP headers or a
                    # TLS handshake. A duplicate survives SSL's ownership transfer
                    # and HTTPConnection dropping its socket on Connection: close.
                    control_socket = sock.dup()
                    deadline_socket = control_socket
                    def interrupt():
                        try:
                            control_socket.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                    deadline_timer = threading.Timer(max(0, deadline - time.monotonic()), interrupt)
                    deadline_timer.daemon = True
                    deadline_timer.start()
                    return sock
                except BaseException:
                    sock.close()
                    raise
            setattr(conn, "_create_connection", pinned_socket)
            try:
                path = p.path or "/"
                if p.query:
                    path += "?" + p.query
                conn.request("GET", path, headers={"User-Agent": "ZerynBot/secure-fetch", "Accept-Encoding": "identity"})
                response = conn.getresponse()
                try:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.getheader("Location")
                        if not location or hop == 3:
                            return None
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        return None
                    media = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
                    if content_types is not None and media not in content_types:
                        return None
                    if response.getheader("Content-Encoding", "identity").lower() not in ("identity", ""):
                        return None
                    length = response.getheader("Content-Length")
                    if length is not None and (not length.isdecimal() or int(length) > max_bytes):
                        return None
                    body = bytearray()
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return None
                        if conn.sock is not None:
                            conn.sock.settimeout(remaining)
                        chunk = response.read1(min(16384, max_bytes + 1 - len(body)))
                        if time.monotonic() >= deadline:
                            return None
                        if not chunk:
                            if response.length not in (None, 0):
                                return None  # read1() does not raise on premature EOF.
                            return bytes(body), media
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            return None
                finally:
                    response.close()
            finally:
                if deadline_timer is not None:
                    deadline_timer.cancel()
                    deadline_timer.join()
                if deadline_socket is not None:
                    deadline_socket.close()
                conn.close()
    except Exception:
        return None
    finally:
        _SLOTS.release()
    return None


async def async_fetch_public_bytes(url, **kwargs):
    """Run DNS and pinned transport off the bot event loop."""
    return await asyncio.to_thread(fetch_public_bytes, url, **kwargs)
