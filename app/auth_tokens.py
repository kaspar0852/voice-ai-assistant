"""Shared token and password primitives used by the identity and API services."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

JWT_ISSUER = "ai-front-desk-identity"
JWT_AUDIENCE = "ai-front-desk-services"
_PBKDF2_ITERATIONS = 600_000


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def hash_password(password: str) -> str:
    if len(password) < 12:
        raise ValueError("Password must be at least 12 characters long.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${_PBKDF2_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt_text, digest_text = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), _b64decode(salt_text), int(iterations)
        )
        return hmac.compare_digest(candidate, _b64decode(digest_text))
    except (ValueError, TypeError):
        return False


def issue_token(claims: dict[str, Any], secret: str, lifetime_seconds: int = 600) -> str:
    if len(secret) < 32:
        raise RuntimeError("AUTH_JWT_SECRET must contain at least 32 characters.")
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        **claims,
        "iss": JWT_ISSUER,
        "aud": JWT_AUDIENCE,
        "iat": now,
        "exp": now + lifetime_seconds,
        "jti": secrets.token_urlsafe(16),
    }
    signing_input = f"{_b64encode(json.dumps(header, separators=(',', ':')).encode())}.{_b64encode(json.dumps(payload, separators=(',', ':')).encode())}"
    signature = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64encode(signature)}"


def decode_token(token: str, secret: str, expected_type: str | None = None) -> dict[str, Any]:
    if len(secret) < 32:
        raise ValueError("Token validation is not configured.")
    header_part, payload_part, signature_part = token.split(".", 2)
    signing_input = f"{header_part}.{payload_part}"
    expected = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, _b64decode(signature_part)):
        raise ValueError("Invalid token signature.")
    header = json.loads(_b64decode(header_part))
    claims = json.loads(_b64decode(payload_part))
    if header != {"alg": "HS256", "typ": "JWT"}:
        raise ValueError("Unsupported token algorithm.")
    if claims.get("iss") != JWT_ISSUER or claims.get("aud") != JWT_AUDIENCE:
        raise ValueError("Invalid token issuer or audience.")
    if int(claims.get("exp", 0)) <= int(time.time()):
        raise ValueError("Token expired.")
    if expected_type is not None and claims.get("typ") != expected_type:
        raise ValueError("Wrong token type.")
    return claims


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
