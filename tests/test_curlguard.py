"""curl_cffi (yt-dlp browser impersonation) uses native sockets; curlguard must keep it inside netguard."""
from __future__ import annotations

import http.server
import socket
import threading

import pytest

pytest.importorskip("curl_cffi")

import yt_dlp  # noqa: E402
from yt_dlp.networking import Request  # noqa: E402
from yt_dlp.networking.exceptions import HTTPError, TransportError  # noqa: E402
from yt_dlp.networking.impersonate import ImpersonateTarget  # noqa: E402

from mtrends.platforms import ytdlp_adapter  # noqa: E402,F401 - installs the guard
from mtrends.security import curlguard  # noqa: E402
from mtrends.security.netguard import guarded  # noqa: E402


def _local_server():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b"internal secret"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _impersonated(url: str):
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        return ydl.urlopen(Request(url, extensions={"impersonate": ImpersonateTarget("chrome")}))


def test_guard_installed_on_curl_handler():
    from yt_dlp.networking._curlcffi import CurlCFFIRH
    assert ytdlp_adapter.IMPERSONATION_AVAILABLE and CurlCFFIRH._mtrends_guarded


def test_impersonated_request_to_loopback_is_refused():
    srv = _local_server()
    try:
        with guarded(), pytest.raises((HTTPError, TransportError)):
            _impersonated(f"http://127.0.0.1:{srv.server_address[1]}/")
        with guarded(), pytest.raises((HTTPError, TransportError)):
            _impersonated("http://169.254.169.254/latest/meta-data/")
    finally:
        srv.shutdown()


def test_proxy_refuses_other_ports_and_private_connect():
    host, port = curlguard.proxy_url().rsplit(":", 1)
    for target in (b"CONNECT 10.0.0.1:443 HTTP/1.1", b"CONNECT example.com:22 HTTP/1.1", b"GET http://127.0.0.1/ HTTP/1.1"):
        s = socket.create_connection(("127.0.0.1", int(port)), timeout=10)
        s.sendall(target + b"\r\nHost: x\r\n\r\n")
        assert s.recv(100).startswith(b"HTTP/1.1 403"), target
        s.close()


@pytest.mark.skipif(not __import__("os").environ.get("MTRENDS_NET_TESTS"), reason="needs internet")
def test_impersonated_public_request_works():
    r = _impersonated("https://www.dailymotion.com/robots.txt")
    assert r.status == 200 and r.extensions.get("impersonate")


def test_impersonation_only_for_opted_in_platforms():
    from mtrends.platforms.registry import registry
    assert registry.get("dailymotion").impersonate and registry.get("tiktok").impersonate
    assert not registry.get("vimeo").impersonate and not registry.get("youtube").impersonate
    with registry.get("vimeo")._ydl({"quiet": True}) as ydl:
        assert "CurlCFFI" not in ydl._request_director.handlers
    with registry.get("dailymotion")._ydl({"quiet": True}) as ydl:
        assert "CurlCFFI" in ydl._request_director.handlers
