"""Bearer tokens (ADR-0010). Identity comes only from a verified token's `sub`, never from a request body.

Dev/test: HS256 with AUTH_DEV_SIGNING_KEY. Production would verify RS256 tokens from the company IdP (week 6).
"""

from __future__ import annotations

import time

import jwt

from core.config import Settings
from core.types import valid_id

ALGORITHM = "HS256"
CLOCK_SKEW_S = 60


class InvalidToken(Exception):
    """Any verification failure. Callers map it to HTTP 401 without detail."""


def _key(settings: Settings) -> str:
    if settings.auth_dev_signing_key is None:
        raise InvalidToken("no signing key configured")
    return settings.auth_dev_signing_key.get_secret_value()


def mint(user_id: str, settings: Settings, *, ttl_s: int | None = None, now: float | None = None) -> str:
    if settings.app_env != "dev":
        raise RuntimeError("dev tokens can only be minted when APP_ENV=dev")
    if not valid_id(user_id):
        raise ValueError(f"invalid user id: {user_id!r}")
    issued = int(now if now is not None else time.time())
    claims = {
        "sub": user_id,
        "iss": settings.auth_issuer,
        "aud": settings.auth_audience,
        "iat": issued,
        "exp": issued + (ttl_s if ttl_s is not None else settings.auth_token_ttl_s),
    }
    return jwt.encode(claims, _key(settings), algorithm=ALGORITHM)


def verify(token: str, settings: Settings) -> str:
    """Return the user id, or raise InvalidToken. Algorithm is pinned: `alg: none` and RS/HS confusion fail."""
    try:
        claims = jwt.decode(
            token,
            _key(settings),
            algorithms=[ALGORITHM],
            audience=settings.auth_audience,
            issuer=settings.auth_issuer,
            options={"require": ["sub", "exp", "iat", "iss", "aud"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidToken(type(exc).__name__) from exc
    sub = claims.get("sub")
    if not isinstance(sub, str) or not valid_id(sub):
        raise InvalidToken("bad subject")
    iat, exp = claims.get("iat"), claims.get("exp")
    if not isinstance(iat, int) or not isinstance(exp, int):
        raise InvalidToken("bad timestamps")
    if iat > time.time() + CLOCK_SKEW_S:
        raise InvalidToken("issued in the future")
    if exp - iat > settings.auth_token_max_lifetime_s:
        raise InvalidToken("lifetime too long")  # audit api-auth#10
    return sub
