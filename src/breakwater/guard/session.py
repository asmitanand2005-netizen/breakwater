"""What the gateway remembers of one agent session: the user's words, trusted results, and taint.

MCP has no sessions any more, so the host application names one in each request's _meta. The host is
trusted to pass on what the user really said. The model is not: it only controls tool arguments.
"""

import asyncio
import hashlib
import json
import secrets
from dataclasses import dataclass, field
from typing import Any

from redis.asyncio import Redis

from breakwater.guard.rules import Trusted, leaves

SESSION_KEY = "breakwater/session"
USER_KEY = "breakwater/userMessage"
APPROVAL_KEY = "breakwater/approval"
TTL_SECONDS = 24 * 3600  # since the last call. A session idle for longer starts clean, taint included
APPROVAL_SECONDS = 600
TOO_MUCH = "\0"  # stands for arguments too long to keep. From then on no result vouches for anything
MAX_TEXTS, MAX_CHARS, MAX_TOTAL = (
    200,
    50_000,
    500_000,
)  # What does not fit cannot prove an origin, so the user is asked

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
    trusted: Trusted = field(default_factory=Trusted)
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

    async def _fits(self, key: str, part: str, text: str) -> bool:
        if len(text) > MAX_CHARS:
            return False
        async with self._redis.pipeline(transaction=True) as p:
            p.hincrby(f"{key}:size", part, len(text))
            p.expire(f"{key}:size", TTL_SECONDS)
            total, _ = await p.execute()
        return bool(total <= MAX_TOTAL)

    async def _add(self, key: str, part: str, text: str) -> None:
        name = f"{key}:{part}"
        if await self._redis.sismember(name, text) or await self._redis.scard(name) >= MAX_TEXTS:  # type: ignore[misc]
            return
        if await self._fits(key, part, text):
            async with self._redis.pipeline(transaction=True) as p:
                p.sadd(name, text)
                p.expire(name, TTL_SECONDS)
                await p.execute()

    async def add_user(self, key: str, text: str) -> None:
        await self._add(key, "user", text)

    async def add_sent(self, key: str, arguments: Any) -> None:
        """What the model is about to send to a tool. Nothing can be left out here: see add_trusted."""
        text = await asyncio.to_thread(lambda: "\n".join(str(v) for v in leaves(arguments) if v is not None))
        fits = await self._fits(key, "sent", text)
        async with self._redis.pipeline(transaction=True) as p:
            p.rpush(f"{key}:sent", text if fits else TOO_MUCH)
            p.expire(f"{key}:sent", TTL_SECONDS)
            await p.execute()

    async def add_trusted(self, key: str, text: str) -> None:
        """Kept with the number of calls before it, since only what was sent earlier can be an echo."""
        sent = await self._redis.llen(f"{key}:sent")  # type: ignore[misc]
        if sent <= MAX_TEXTS and TOO_MUCH.encode() not in await self._redis.lrange(f"{key}:sent", 0, -1):  # type: ignore[misc]
            await self._add(key, "trusted", json.dumps([text, sent]))

    async def taint(self, key: str, why: str) -> None:
        async with self._redis.pipeline(transaction=True) as p:
            p.sadd(f"{key}:taint", why)
            p.expire(f"{key}:taint", TTL_SECONDS)
            await p.execute()

    async def load(self, key: str) -> Session:
        async with self._redis.pipeline(transaction=True) as p:
            p.smembers(f"{key}:user")
            p.smembers(f"{key}:trusted")
            p.smembers(f"{key}:taint")
            p.lrange(f"{key}:sent", 0, MAX_TEXTS)
            for part in (
                "user",
                "trusted",
                "taint",
                "sent",
                "size",
            ):  # one lifetime: taint must not run out first
                p.expire(f"{key}:{part}", TTL_SECONDS)
            user, trusted, why, sent, *_ = await p.execute()
        return Session(
            [u.decode() for u in user],
            Trusted([json.loads(t) for t in trusted], [t.decode() for t in sent]),
            ", ".join(sorted(w.decode() for w in why)) or None,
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
