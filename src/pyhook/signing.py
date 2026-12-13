"""Webhook signatures: what PyHook sends, and how a receiver checks it."""

import hashlib
import hmac
import time

TOLERANCE_SECONDS = 300


def sign(secret: str, timestamp: int, body: bytes) -> str:
    """Return the Webhook-Signature header value for this body and timestamp."""
    # the timestamp is part of the signed content, so an old request can't be replayed with a new time
    signed_content = f"{timestamp}.".encode() + body
    digest = hmac.new(secret.encode(), signed_content, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def verify(secret: str, body: bytes, timestamp: str, signature: str) -> bool:
    """What a receiver runs: True only for an untampered body signed in the last five minutes."""
    if not timestamp.isdigit():
        return False
    if abs(time.time() - int(timestamp)) > TOLERANCE_SECONDS:
        return False
    expected = sign(secret, int(timestamp), body)
    # compare_digest takes the same time whatever matches, so the signature can't be guessed byte by byte
    return hmac.compare_digest(expected, signature)
