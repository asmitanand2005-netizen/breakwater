"""Append-only, hash-chained audit log in PostgreSQL.

    h_n = SHA256(h_{n-1} || canonical_json(e_n))

The event is stored as the exact text that was hashed. Chain id, sequence and time are part of it, so
moving a row to another place or chain breaks the hash too.
"""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

import asyncpg

GENESIS = bytes(32)


def canonical_json(event: dict[str, Any]) -> str:
    """Sorted keys, no spaces, UTF-8. NaN and infinity are refused: they are not JSON."""
    return json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def next_hash(previous: bytes, event: str) -> bytes:
    return hashlib.sha256(previous + event.encode()).digest()


async def append(pool: asyncpg.Pool, chain: str, event: dict[str, Any]) -> int:
    """Commit one event and return its sequence number.

    The lock on the chain's head row is held only for this transaction, never while a tool runs.
    Redact personal data before calling this: a hashed row cannot be edited later.
    """
    async with pool.acquire() as db, db.transaction():
        await db.execute(
            "INSERT INTO audit_head (chain_id, sequence, head_hash) VALUES ($1, 0, $2)"
            " ON CONFLICT DO NOTHING",
            chain, GENESIS,
        )  # fmt: skip
        head = await db.fetchrow(
            "SELECT sequence, head_hash FROM audit_head WHERE chain_id = $1 FOR UPDATE", chain
        )
        assert head
        sequence = head["sequence"] + 1
        text = canonical_json(
            {**event, "chain": chain, "sequence": sequence, "time": datetime.now(UTC).isoformat()}
        )
        row_hash = next_hash(head["head_hash"], text)
        await db.execute(
            "INSERT INTO audit_log (chain_id, sequence, event, previous_hash, row_hash)"
            " VALUES ($1, $2, $3, $4, $5)",
            chain, sequence, text, head["head_hash"], row_hash,
        )  # fmt: skip
        await db.execute(
            "UPDATE audit_head SET sequence = $2, head_hash = $3 WHERE chain_id = $1",
            chain,
            sequence,
            row_hash,
        )
        return sequence
