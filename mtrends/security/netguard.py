"""Outbound connection guard for code we do not control (yt-dlp).

``validate_public_url`` only checks the URL a user submitted. yt-dlp then makes
its own requests: API calls, redirects, CDN media URLs, HLS/DASH fragments,
thumbnails. Any of those could point at 127.0.0.1, 169.254.169.254 or a
private network, either through a redirect or through DNS that changes
between our check and yt-dlp's connect (rebinding).

This module wraps ``socket.socket.connect`` / ``connect_ex``. Inside a
``guarded()`` block (entered in each yt-dlp worker thread), every TCP/UDP
connect to a non-public address raises ``BlockedConnection`` *at connect time,
with the address actually being dialled*. That covers every Python HTTP stack
yt-dlp may use (urllib, requests/urllib3, websockets), because all of them end
in ``socket.socket.connect``. Threads outside a guarded block (our httpx client,
S3/MinIO on a private network, the database) are unaffected.

Not covered: child processes. yt-dlp is configured never to hand network
downloads to ffmpeg (see ``ytdlp_adapter._base_opts``); as defence in depth,
production should also apply the outbound network policy in SECURITY.md.
"""
from __future__ import annotations

import ipaddress
import socket
import threading
from contextlib import contextmanager
from typing import Iterator

from .urls import _is_public_ip

_state = threading.local()
_installed = False
_install_lock = threading.Lock()
_orig_connect = socket.socket.connect
_orig_connect_ex = socket.socket.connect_ex


class BlockedConnection(OSError):
    """Raised instead of connecting to a private/reserved address."""


def _check(sock: socket.socket, address) -> None:
    if not getattr(_state, "active", 0):
        return
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        raise BlockedConnection("Only IP connections are allowed for media extraction.")
    host = address[0] if isinstance(address, tuple) else address
    try:
        ip = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        # connect() with a hostname resolves internally; resolve here and check every address.
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError as exc:
            raise BlockedConnection(f"Could not resolve {host!r}") from exc
        for info in infos:
            if not _is_public_ip(ipaddress.ip_address(info[4][0].split("%")[0])):
                raise BlockedConnection("Blocked connection to a private or reserved address.")
        return
    if not _is_public_ip(ip):
        raise BlockedConnection("Blocked connection to a private or reserved address.")


def _guarded_connect(self, address):
    _check(self, address)
    return _orig_connect(self, address)


def _guarded_connect_ex(self, address):
    _check(self, address)
    return _orig_connect_ex(self, address)


def install() -> None:
    global _installed
    with _install_lock:
        if not _installed:
            socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
            socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
            _installed = True


@contextmanager
def guarded() -> Iterator[None]:
    """Block non-public outbound connections made by this thread for the duration."""
    install()
    _state.active = getattr(_state, "active", 0) + 1
    try:
        yield
    finally:
        _state.active -= 1


def is_active() -> bool:
    return bool(getattr(_state, "active", 0))
