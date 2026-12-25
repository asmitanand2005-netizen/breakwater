"""API keys for the model routes. MCP uses OAuth instead."""

import asyncio
import hashlib
import secrets
import time

import asyncpg

from breakwater.core.errors import GatewayError

CACHE_SECONDS = 60.0  # a revoked key keeps working for up to this long
MAX_CACHED = 10_000


def hash_key(key: str) -> bytes:
    """Plain SHA-256 is enough: keys are 256 random bits, so there is nothing to guess offline."""
    return hashlib.sha256(key.encode()).digest()


async def create_key(pool: asyncpg.Pool, tenant: str, label: str = "") -> str:
    key = f"bw-{secrets.token_urlsafe(32)}"
    await pool.execute(
        "INSERT INTO api_key (key_hash, tenant, label) VALUES ($1, $2, $3)", hash_key(key), tenant, label
    )
    return key


class KeyStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool
        self._cache: dict[bytes, tuple[float, str]] = {}

    async def tenant(self, authorization: str) -> str:
        """The tenant for an Authorization header, or a 401."""
        scheme, _, key = authorization.partition(" ")
        if scheme.lower() != "bearer" or not key:
            raise GatewayError(401, "invalid_api_key", "Send your key as: Authorization: Bearer <key>")
        digest = hash_key(key.strip())
        hit = self._cache.get(digest)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        try:
            async with asyncio.timeout(5):  # also covers waiting for a free connection
                tenant = await self._pool.fetchval(
                    "SELECT tenant FROM api_key WHERE key_hash = $1 AND revoked_at IS NULL", digest
                )
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError) as e:
            raise GatewayError(503, "auth_unavailable", "Cannot check the API key right now", 1) from e
        if tenant is None:
            self._cache.pop(digest, None)
            raise GatewayError(401, "invalid_api_key", "Unknown or revoked API key")
        if len(self._cache) >= MAX_CACHED:
            self._cache.clear()
        self._cache[digest] = (time.monotonic() + CACHE_SECONDS, tenant)
        return tenant
