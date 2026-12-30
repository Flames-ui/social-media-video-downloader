"""HMAC-signed, expiring download tokens."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def sign(secret: str, job_id: str, output: str, expires_at: int) -> str:
    msg = f"{job_id}:{output}:{expires_at}".encode()
    return _b64(hmac.new(secret.encode(), msg, hashlib.sha256).digest())


def make_token(secret: str, job_id: str, output: str, ttl: int) -> tuple[str, int]:
    exp = int(time.time()) + ttl
    return f"{exp}.{sign(secret, job_id, output, exp)}", exp


def verify_token(secret: str, job_id: str, output: str, token: str) -> bool:
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < time.time():
        return False
    return hmac.compare_digest(sig, sign(secret, job_id, output, exp))


def token_state(secret: str, job_id: str, output: str, token: str) -> str:
    """'valid', 'expired' (authentic but past its expiry) or 'invalid'."""
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return "invalid"
    if not hmac.compare_digest(sig, sign(secret, job_id, output, exp)):
        return "invalid"
    return "expired" if exp < time.time() else "valid"
