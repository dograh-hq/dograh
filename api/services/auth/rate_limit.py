"""Redis-backed throttling for local email/password auth endpoints.

Login and signup are unauthenticated and otherwise let a caller drive unlimited
bcrypt checks or account creation. Fixed-window counters live in Redis so the
limit holds across every API worker, and the Redis error path fails closed with
HTTP 503 instead of silently dropping the throttle.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass

from fastapi import HTTPException, Request, status
from loguru import logger
from redis.asyncio import Redis
from redis.exceptions import RedisError

from api.constants import (
    AUTH_LOGIN_EMAIL_MAX_ATTEMPTS,
    AUTH_LOGIN_EMAIL_WINDOW_SECONDS,
    AUTH_LOGIN_IP_MAX_ATTEMPTS,
    AUTH_LOGIN_IP_WINDOW_SECONDS,
    AUTH_SIGNUP_IP_MAX_ATTEMPTS,
    AUTH_SIGNUP_IP_WINDOW_SECONDS,
    REDIS_URL,
)

_FIXED_WINDOW_LUA = """
local current = redis.call('INCR', KEYS[1])
local ttl = redis.call('PTTL', KEYS[1])
if current == 1 or ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    retry_after_seconds: int = 0


class AuthRateLimitUnavailable(RuntimeError):
    """Raised when the shared rate-limit store cannot be reached."""


class AuthRateLimiter:
    def __init__(self, redis_url: str | None = None):
        self._redis_url = redis_url or REDIS_URL
        self._redis: Redis | None = None

    def _client(self) -> Redis:
        if self._redis is None:
            # Bounded timeouts so a black-holed Redis fails closed with 503
            # instead of hanging the auth request.
            self._redis = Redis.from_url(
                self._redis_url,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
            )
        return self._redis

    async def hit(
        self, key: str, *, limit: int, window_seconds: int
    ) -> RateLimitResult:
        if limit <= 0 or window_seconds <= 0:
            raise ValueError("limit and window_seconds must be positive")
        try:
            count, ttl_ms = await self._client().eval(
                _FIXED_WINDOW_LUA, 1, key, int(window_seconds * 1000)
            )
        except (RedisError, OSError) as exc:
            logger.error(f"Auth rate limiter unavailable: {exc}")
            raise AuthRateLimitUnavailable("rate limit store unavailable") from exc

        if int(count) <= limit:
            return RateLimitResult(allowed=True)
        retry_after = max(1, math.ceil(max(int(ttl_ms), 1000) / 1000))
        return RateLimitResult(allowed=False, retry_after_seconds=retry_after)

    async def reset(self, key: str) -> None:
        try:
            await self._client().delete(key)
        except (RedisError, OSError) as exc:
            logger.error(f"Auth rate limiter reset failed: {exc}")
            raise AuthRateLimitUnavailable("rate limit store unavailable") from exc

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None


_limiter: AuthRateLimiter | None = None


def get_auth_rate_limiter() -> AuthRateLimiter:
    global _limiter
    if _limiter is None:
        _limiter = AuthRateLimiter()
    return _limiter


def client_ip(request: Request) -> str:
    """Caller address; uvicorn resolves trusted X-Forwarded-For into request.client."""
    return request.client.host if request.client else "unknown"


def _email_key(email: str) -> str:
    normalized = email.strip().lower().encode("utf-8")
    digest = hashlib.sha256(normalized).hexdigest()
    return f"auth:login:email:{digest}"


async def _enforce(
    limiter: AuthRateLimiter,
    key: str,
    *,
    limit: int,
    window_seconds: int,
    detail: str,
) -> None:
    try:
        result = await limiter.hit(key, limit=limit, window_seconds=window_seconds)
    except AuthRateLimitUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is temporarily unavailable. Try again shortly.",
        ) from exc

    if not result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )


async def enforce_login_rate_limit(
    limiter: AuthRateLimiter, *, email: str, ip: str
) -> None:
    detail = "Too many login attempts. Try again later."
    await _enforce(
        limiter,
        f"auth:login:ip:{ip}",
        limit=AUTH_LOGIN_IP_MAX_ATTEMPTS,
        window_seconds=AUTH_LOGIN_IP_WINDOW_SECONDS,
        detail=detail,
    )
    await _enforce(
        limiter,
        _email_key(email),
        limit=AUTH_LOGIN_EMAIL_MAX_ATTEMPTS,
        window_seconds=AUTH_LOGIN_EMAIL_WINDOW_SECONDS,
        detail=detail,
    )


async def reset_login_email_limit(limiter: AuthRateLimiter, *, email: str) -> None:
    try:
        await limiter.reset(_email_key(email))
    except AuthRateLimitUnavailable as exc:
        # Fail closed like the enforcement path: issuing a session while the
        # limiter is down could leave the account throttled with no signal.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is temporarily unavailable. Try again shortly.",
        ) from exc


async def enforce_signup_rate_limit(limiter: AuthRateLimiter, *, ip: str) -> None:
    await _enforce(
        limiter,
        f"auth:signup:ip:{ip}",
        limit=AUTH_SIGNUP_IP_MAX_ATTEMPTS,
        window_seconds=AUTH_SIGNUP_IP_WINDOW_SECONDS,
        detail="Too many signup attempts. Try again later.",
    )
