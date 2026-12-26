"""Which tenant may use which tool. No row means no."""

from dataclasses import dataclass

import asyncpg
import msgspec

from breakwater.guard.rules import Rules, stored


@dataclass(frozen=True)
class Policy:
    server: str
    tool: str
    scope: str
    tool_hash: bytes
    rules: Rules | None = None


def _policy(row: asyncpg.Record) -> Policy:
    rules = msgspec.json.decode(row["rules"], type=Rules) if row["rules"] else None
    return Policy(row["server"], row["tool"], row["scope"], row["tool_hash"], rules)


class PolicyStore:
    """Read on every request, so a withdrawn approval counts from the next call on."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def one(self, tenant: str, server: str, tool: str) -> Policy | None:
        row = await self._pool.fetchrow(
            "SELECT server, tool, scope, tool_hash, rules FROM tool_policy"
            " WHERE tenant = $1 AND server = $2 AND tool = $3", tenant, server, tool,
        )  # fmt: skip
        return _policy(row) if row else None

    async def all(self, tenant: str) -> list[Policy]:
        rows = await self._pool.fetch(
            "SELECT server, tool, scope, tool_hash, rules FROM tool_policy WHERE tenant = $1"
            " ORDER BY server, tool", tenant,
        )  # fmt: skip
        return [_policy(r) for r in rows]


async def approve(db: asyncpg.Connection, tenant: str, policy: Policy) -> int:
    """Returns the version: 1 at first, one more each time the tool is approved again."""
    return await db.fetchval(
        "INSERT INTO tool_policy (tenant, server, tool, scope, tool_hash, rules)"
        " VALUES ($1, $2, $3, $4, $5, $6)"
        " ON CONFLICT (tenant, server, tool) DO UPDATE SET scope = excluded.scope,"
        " tool_hash = excluded.tool_hash, rules = excluded.rules,"
        " version = tool_policy.version + 1, approved_at = now()"
        " RETURNING version",
        tenant, policy.server, policy.tool, policy.scope, policy.tool_hash,
        stored(policy.rules) if policy.rules else None,
    )  # fmt: skip
