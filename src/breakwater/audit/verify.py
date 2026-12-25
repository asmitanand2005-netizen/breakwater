"""Recompute the chains and compare them with the published heads."""

import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime

import asyncpg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from breakwater.audit.anchor import Anchor
from breakwater.audit.chain import GENESIS, next_hash


@dataclass
class Report:
    chain: str
    rows: int = 0
    anchored: int = 0  # highest sequence covered by a published, matching head
    problem: str | None = None
    first_bad: int | None = None
    waiting_minutes: float = 0.0  # age of the oldest row no published head covers. By the log's own clock
    open_intents: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.problem is None

    def fail(self, sequence: int, problem: str) -> "Report":
        if self.first_bad is None or sequence < self.first_bad:
            self.first_bad, self.problem = sequence, problem
        return self


async def verify_chain(
    db: asyncpg.Connection, chain: str, anchors: list[Anchor], publishing: bool = True
) -> Report:
    """anchors must already have good signatures. Reads one consistent snapshot."""
    report = Report(chain)
    expected: dict[int, str] = {}
    for a in anchors:
        if expected.setdefault(a.sequence, a.head) != a.head:
            return report.fail(a.sequence, f"two different heads were published for row {a.sequence}")
    previous, sequence = GENESIS, 0
    intents: dict[str, None] = {}
    waiting_since: datetime | None = None
    async with db.transaction(isolation="repeatable_read", readonly=True):
        async for row in db.cursor(
            "SELECT sequence, event, previous_hash, row_hash FROM audit_log WHERE chain_id = $1"
            " ORDER BY sequence", chain,
        ):  # fmt: skip
            sequence += 1
            report.rows += 1
            if row["sequence"] != sequence:
                return report.fail(sequence, f"row {sequence} is missing")
            if row["previous_hash"] != previous:
                return report.fail(sequence, f"row {sequence} does not link to the row before it")
            if next_hash(previous, row["event"]) != row["row_hash"]:
                return report.fail(sequence, f"row {sequence} was changed: its hash does not match")
            if sequence in expected:
                if expected[sequence] != row["row_hash"].hex():
                    return report.fail(
                        report.anchored + 1,
                        f"the chain was rewritten: row {sequence} differs from the published head,"
                        f" so the change is somewhere in rows {report.anchored + 1} to {sequence}",
                    )
                report.anchored, waiting_since = sequence, None
            previous = row["row_hash"]
            try:
                event = json.loads(row["event"])
                time = datetime.fromisoformat(event["time"])
                if time.tzinfo is None:
                    raise ValueError("no time zone")
                kind = event.get("type")
                call_id = str(event["call_id"]) if kind in ("intent", "result") else ""
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                return report.fail(sequence, f"row {sequence} is not something the gateway wrote")
            if sequence not in expected and waiting_since is None:
                waiting_since = time
            if kind == "intent":
                intents[call_id] = None
            elif kind == "result":
                intents.pop(call_id, None)
        head = await db.fetchrow("SELECT sequence, head_hash FROM audit_head WHERE chain_id = $1", chain)
    report.open_intents = list(intents)
    if waiting_since and publishing:  # also when this chain never got a head
        waited = datetime.now(UTC) - waiting_since
        report.waiting_minutes = waited.total_seconds() / 60
    if missing := [s for s in expected if s > sequence]:
        return report.fail(
            sequence + 1, f"the chain was cut: it ends at {sequence}, a published head covers {max(missing)}"
        )
    if head is None or (head["sequence"], head["head_hash"]) != (sequence, previous):
        return report.fail(sequence + 1, f"the stored head does not match the last row ({sequence})")
    return report


async def verify(
    dsn: str, anchors: list[Anchor], key: Ed25519PublicKey | None, chain: str | None = None
) -> list[Report]:
    """Checks every chain in the database or in the anchors, so deleting a whole chain is noticed."""
    by_chain: dict[str, list[Anchor]] = defaultdict(list)
    for a in anchors:
        if key is None or not a.check(key):
            raise ValueError(f"anchor for {a.chain} at {a.sequence} has a bad signature")
        by_chain[a.chain].append(a)
    db = await asyncpg.connect(dsn)
    try:
        found = {
            r["chain_id"]
            for r in await db.fetch("SELECT chain_id FROM audit_head UNION SELECT chain_id FROM audit_log")
        }
        names = [chain] if chain else sorted(found | set(by_chain))
        return [await verify_chain(db, c, by_chain[c], bool(anchors)) for c in names]
    finally:
        await db.close()
