"""API keys for the model routes. MCP uses OAuth instead."""

import asyncio
import hashlib
import secrets
import time

import asyncpg

from breakwater.core.errors import GatewayError

CACHE_SECONDS = 60.0  # a revoked key keeps working for up to this long
MAX_CACHED = 10_000
LOOKUP_SECONDS = 5.0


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
        self._queries: set[asyncio.Future[str | None]] = set()
        self._cache: dict[bytes, tuple[float, str]] = {}

    async def _look_up(self, digest: bytes) -> str | None:
        """Give up after 5 s even if the database is so stuck that cancelling the query hangs too."""
        query = asyncio.ensure_future(
            self._pool.fetchval(
                "SELECT tenant FROM api_key WHERE key_hash = $1 AND revoked_at IS NULL", digest
            )
        )
        self._queries.add(query)
        query.add_done_callback(self._finished)
        try:
            done, _ = await asyncio.wait({query}, timeout=LOOKUP_SECONDS)
            if not done:
                raise TimeoutError
            return query.result()
        finally:
            query.cancel()  # does nothing to a finished one

    def _finished(self, query: asyncio.Future[str | None]) -> None:
        self._queries.discard(query)
        if not query.cancelled():
            query.exception()  # seen; the caller has had its answer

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
            tenant = await self._look_up(digest)
        except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError) as e:
            raise GatewayError(503, "auth_unavailable", "Cannot check the API key right now", 1) from e
        if tenant is None:
            self._cache.pop(digest, None)
            raise GatewayError(401, "invalid_api_key", "Unknown or revoked API key")
        if len(self._cache) >= MAX_CACHED:
            self._cache.clear()
        self._cache[digest] = (time.monotonic() + CACHE_SECONDS, tenant)
        return tenant
