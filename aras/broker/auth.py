"""HMAC-signed lease tokens."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any


def _secret() -> bytes:
    return os.environ.get("ARAS_LEASE_SECRET", "aras-dev-secret").encode("utf-8")


def sign_lease(claims: dict[str, Any]) -> str:
    body = json.dumps(claims, sort_keys=True, separators=(",", ":"))
    sig = hmac.new(_secret(), body.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify_lease_token(token: str) -> dict[str, Any] | None:
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        return None
    expected = hmac.new(_secret(), body.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        claims = json.loads(body)
    except json.JSONDecodeError:
        return None
    if claims.get("expires_at", 0) < time.time():
        return None
    if claims.get("revoked"):
        return None
    return claims


def integrity_hash(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()