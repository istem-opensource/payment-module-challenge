"""Signing and verification of gateway notifications.

signature = hex(HMAC-SHA256(secret, f"{timestamp}.{raw_body}"))

Binding the timestamp into the signature lets the receiver reject stale
deliveries; the event identifier inside the body rejects exact replays."""
from __future__ import annotations

import hashlib
import hmac
import time

from .errors import SignatureInvalid

TIMESTAMP_HEADER = "X-PayBridge-Timestamp"
SIGNATURE_HEADER = "X-PayBridge-Signature"


def sign(secret: str, body: bytes, timestamp: int | None = None) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    digest = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {TIMESTAMP_HEADER: ts, SIGNATURE_HEADER: digest}


def verify(secret: str, body: bytes, timestamp: str | None, signature: str | None,
           tolerance_s: int, now: float | None = None) -> None:
    if not secret:
        raise SignatureInvalid("webhook secret is not configured; refusing all notifications")
    if not timestamp or not signature:
        raise SignatureInvalid("missing signature headers")
    try:
        ts = int(timestamp)
    except ValueError as exc:
        raise SignatureInvalid("malformed timestamp") from exc
    expected = hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise SignatureInvalid("signature mismatch")
    current = time.time() if now is None else now
    if abs(current - ts) > tolerance_s:
        raise SignatureInvalid("timestamp outside the accepted window")
