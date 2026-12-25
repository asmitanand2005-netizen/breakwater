"""What the gateway remembers of one agent session: the user's words, trusted results, and taint.

MCP has no sessions any more, so the host application names one in each request's _meta. The host is
trusted to pass on what the user really said. The model is not: it only controls tool arguments.
"""

import hashlib
import secrets
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis

SESSION_KEY = "breakwater/session"
USER_KEY = "breakwater/userMessage"
APPROVAL_KEY = "breakwater/approval"
TTL_SECONDS = 24 * 3600  # since the last call. A session idle for longer starts clean, taint included
APPROVAL_SECONDS = 600
MAX_TEXTS, MAX_CHARS = 200, 50_000  # What does not fit cannot prove an origin, so the user is asked

NUMBER = """
local out = {}
for i, value in ipairs(ARGV) do
  if i > 1 then
    local kind = string.match(value, '^%u+')
    local n = redis.call('HGET', KEYS[1], value)
    if not n then
      n = redis.call('HINCRBY', KEYS[1], kind, 1)
      redis.call('HSET', KEYS[1], value, n)
    end
    out[#out + 1] = tonumber(n)
  end
end
redis.call('EXPIRE', KEYS[1], ARGV[1])
return out
"""


@dataclass
class Session:
    user: list[str] = field(default_factory=list)
    trusted: list[str] = field(default_factory=list)
    taint: str | None = None  # why


@dataclass(frozen=True)
class Meta:
    session: str | None
    user: str | None
    approval: str | None


def read_meta(meta: Any) -> Meta:
    def text(key: str) -> str | None:
        value = (meta or {}).get(key)
        return value if isinstance(value, str) and value else None

    return Meta(text(SESSION_KEY), text(USER_KEY), text(APPROVAL_KEY))


class SessionStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._number = redis.register_script(NUMBER)

    @staticmethod
    def key(tenant: str, subject: str, session: str) -> str:
        """Hashed with lengths, so no choice of names makes two sessions meet."""
        parts = "".join(f"{len(p)}:{p}" for p in (tenant, subject, session))
        return "session:" + hashlib.sha256(parts.encode()).hexdigest()

    async def _add(self, key: str, text: str) -> None:
        if len(text) <= MAX_CHARS and await self._redis.scard(key) < MAX_TEXTS:  # type: ignore[misc]
            async with self._redis.pipeline(transaction=True) as p:
                p.sadd(key, text)
                p.expire(key, TTL_SECONDS)
                await p.execute()

    async def add_user(self, key: str, text: str) -> None:
        await self._add(f"{key}:user", text)

    async def add_trusted(self, key: str, text: str) -> None:
        await self._add(f"{key}:trusted", text)

    async def taint(self, key: str, why: str) -> None:
        await self._redis.set(f"{key}:taint", why, ex=TTL_SECONDS)

    async def load(self, key: str) -> Session:
        async with self._redis.pipeline(transaction=True) as p:
            p.smembers(f"{key}:user")
            p.smembers(f"{key}:trusted")
            p.get(f"{key}:taint")
            for part in ("user", "trusted", "taint"):  # one lifetime: taint must not run out first
                p.expire(f"{key}:{part}", TTL_SECONDS)
            user, trusted, why, *_ = await p.execute()
        return Session(
            [u.decode() for u in user], [t.decode() for t in trusted], why.decode() if why else None
        )

    async def ask(self, call: str) -> str:
        """An approval for exactly this call, good for one use."""
        approval = secrets.token_urlsafe(24)
        await self._redis.set(f"approval:{approval}", call, ex=APPROVAL_SECONDS)
        return approval

    async def use_approval(self, approval: str, call: str) -> bool:
        found = await self._redis.getdel(f"approval:{approval}")
        return found == call.encode()

    async def placeholders(self, key: str, values: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
        """The same number for the same value all session long. Only a hash of the value is kept."""
        if not values:
            return {}
        hashed = [f"{kind} {hashlib.sha256((key + value).encode()).hexdigest()}" for kind, value in values]
        numbers = await self._number(keys=[f"{key}:pii"], args=[TTL_SECONDS, *hashed])
        return {(kind, v): f"<{kind}_{n}>" for (kind, v), n in zip(values, numbers, strict=True)}
