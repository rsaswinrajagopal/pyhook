"""Signing and SSRF: the two pieces that need no database."""

import time

import pytest

from pyhook.signing import sign, verify
from pyhook.ssrf import is_public_url

SECRET = "whsec_test"
BODY = b'{"id": "evt_1", "type": "order.created"}'


def test_signature_roundtrip() -> None:
    timestamp = int(time.time())
    signature = sign(SECRET, timestamp, BODY)
    assert signature.startswith("v1=")
    assert verify(SECRET, BODY, str(timestamp), signature)


def test_tampered_body_is_rejected() -> None:
    timestamp = int(time.time())
    signature = sign(SECRET, timestamp, BODY)
    tampered = BODY.replace(b"order.created", b"order.refunded")
    assert not verify(SECRET, tampered, str(timestamp), signature)
    assert not verify("whsec_wrong", BODY, str(timestamp), signature)


def test_stale_timestamp_is_rejected() -> None:
    ten_minutes_ago = int(time.time()) - 600
    signature = sign(SECRET, ten_minutes_ago, BODY)
    assert not verify(SECRET, BODY, str(ten_minutes_ago), signature)


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://8.8.8.8/hook", True),
        ("http://8.8.8.8/hook", False),
        ("https://10.1.2.3/hook", False),
        ("https://172.16.0.1/hook", False),
        ("https://192.168.1.1/hook", False),
        ("https://127.0.0.1/hook", False),
        ("https://169.254.169.254/latest/meta-data", False),
        ("https://[::1]/hook", False),
        ("https://[fd00::1]/hook", False),
        ("https://localhost/hook", False),
        ("not a url", False),
    ],
)
async def test_ssrf_range_check(url: str, allowed: bool) -> None:
    assert await is_public_url(url) is allowed
