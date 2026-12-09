"""Signed tokens that let the engines stay stateless (spec §4, §5.3).

A token is `base64url(json payload) "." base64url(HMAC-SHA256(key, payload))`.
It is not encrypted - MyID may read it - only made impossible to forge or
alter without the signing key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time


class TokenError(ValueError):
    """Forged, altered, expired, or of the wrong kind. The message is for logs."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(key: str, body: bytes) -> bytes:
    return hmac.new(key.encode(), body, hashlib.sha256).digest()


def sign(kind: str, payload: dict, key: str, *, now: float | None = None) -> str:
    body = json.dumps({**payload, "kind": kind, "iat": int(now if now is not None else time.time())},
                      separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()
    return f"{_b64(body)}.{_b64(_mac(key, body))}"


def verify(token: str, kind: str, keys: list[str], ttl_s: float, *, now: float | None = None) -> dict:
    try:
        body_text, mac_text = token.split(".")
        body, mac = _unb64(body_text), _unb64(mac_text)
    except (ValueError, AttributeError) as exc:
        raise TokenError("malformed token") from exc
    # Every key is checked, so the time taken does not reveal which one matched.
    matches = [hmac.compare_digest(mac, _mac(k, body)) for k in keys if k]
    if not any(matches):
        raise TokenError("bad signature")
    payload = json.loads(body)
    if payload.get("kind") != kind:
        raise TokenError(f"not a {kind} token")
    age = (now if now is not None else time.time()) - payload.get("iat", 0)
    if age > ttl_s or age < -60:  # a minute of clock skew between replicas
        raise TokenError("expired")
    return payload


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
