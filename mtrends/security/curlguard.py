"""Keep yt-dlp's browser-impersonation requests (curl_cffi) inside the outbound connection guard.

Some extractors retry with a browser TLS fingerprint when a data-centre IP gets a plain request refused:
Dailymotion's HLS manifest ("Retrying m3u8 download with Chrome impersonation"), TikTok's web page and
others. yt-dlp does that through curl_cffi, whose connections are made in native code (libcurl), so the
``socket.connect`` wrapper in ``netguard`` never sees them.

Every curl_cffi request is therefore sent through a tiny HTTP proxy on 127.0.0.1 that this module runs.
The proxy dials the real destination from Python inside ``guarded()``, so each hop is checked against the
address actually being dialled: the first request, every redirect (curl opens a new tunnel per host), and
DNS rebinding between hops. HTTPS stays end-to-end (CONNECT tunnel), so the impersonated TLS fingerprint
is preserved. Only ports 80 and 443 are tunnelled.

If curl_cffi is not installed nothing happens: yt-dlp then skips impersonation as before.
"""
from __future__ import annotations

import logging
import select
import socket
import socketserver
import threading
import urllib.parse

from .netguard import BlockedConnection, guarded

log = logging.getLogger("mtrends.curlguard")

ALLOWED_PORTS = {80, 443}
_MAX_HEAD = 64 * 1024
_IDLE_TIMEOUT = 60.0

_server: "_Server | None" = None
_lock = threading.Lock()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def _read_head(sock: socket.socket) -> bytes | None:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        buf += chunk
        if len(buf) > _MAX_HEAD:
            return None
    return buf


def _dial(host: str, port: int) -> socket.socket:
    if port not in ALLOWED_PORTS:
        raise BlockedConnection("Only ports 80 and 443 are allowed for media extraction.")
    with guarded():
        return socket.create_connection((host, port), timeout=20)


def _relay(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    while True:
        r, _, x = select.select(socks, [], socks, _IDLE_TIMEOUT)
        if x or not r:
            return
        for s in r:
            data = s.recv(65536)
            if not data:
                return
            (b if s is a else a).sendall(data)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:  # noqa: C901 - small state machine
        client: socket.socket = self.request
        client.settimeout(30)
        upstream = None
        try:
            head = _read_head(client)
            if not head:
                return
            line, _, rest = head.partition(b"\r\n")
            parts = line.decode("latin-1").split(" ")
            if len(parts) != 3:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                return
            method, target, version = parts
            try:
                if method == "CONNECT":
                    host, _, port = target.rpartition(":")
                    upstream = _dial(host.strip("[]"), int(port))
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    u = urllib.parse.urlsplit(target)
                    if u.scheme != "http" or not u.hostname:
                        client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
                        return
                    upstream = _dial(u.hostname, u.port or 80)
                    path = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
                    headers = [h for h in rest.split(b"\r\n") if not h.lower().startswith(b"proxy-")]
                    upstream.sendall(f"{method} {path} {version}\r\n".encode("latin-1") + b"\r\n".join(headers))
            except (BlockedConnection, ValueError):
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            except OSError:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                return
            client.settimeout(None)
            upstream.settimeout(None)
            _relay(client, upstream)
        except OSError:
            pass
        finally:
            if upstream is not None:
                upstream.close()


def proxy_url() -> str:
    """Start the guard proxy once (lazily) and return its URL."""
    global _server
    with _lock:
        if _server is None:
            _server = _Server(("127.0.0.1", 0), _Handler)
            threading.Thread(target=_server.serve_forever, name="curlguard", daemon=True).start()
            log.info("impersonation guard proxy on 127.0.0.1:%d", _server.server_address[1])
        return f"http://127.0.0.1:{_server.server_address[1]}"


def install() -> bool:
    """Route yt-dlp's curl_cffi handler through the guard proxy. Returns False when curl_cffi is unavailable."""
    try:
        from yt_dlp.networking._curlcffi import CurlCFFIRH
    except Exception:  # noqa: BLE001 - curl_cffi missing or an unsupported version: impersonation stays off
        return False
    if getattr(CurlCFFIRH, "_mtrends_guarded", False):
        return True

    def _get_proxies(self, request):  # every curl_cffi request, whatever proxy the caller asked for
        # "no": "" also overrides any NO_PROXY environment variable libcurl would otherwise honour.
        return {"all": proxy_url(), "no": ""}

    CurlCFFIRH._get_proxies = _get_proxies  # type: ignore[method-assign]
    CurlCFFIRH._mtrends_guarded = True  # type: ignore[attr-defined]
    return True
