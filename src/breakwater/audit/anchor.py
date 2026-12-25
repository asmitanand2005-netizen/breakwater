"""Signs each chain's head and publishes it in a separate Git repository.

Whoever controls the database can rebuild the whole chain with valid hashes. They cannot change what
was already published, as long as they do not also control that repository and its clones.
"""

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from breakwater.audit.chain import canonical_json

log = logging.getLogger("breakwater.audit")

EVERY_SECONDS = 300
FILE = "anchors.jsonl"


@dataclass(frozen=True)
class Anchor:
    chain: str
    sequence: int
    head: str  # hex
    time: str
    signature: str  # base64, over the canonical JSON of the other fields

    def signed_text(self) -> bytes:
        return canonical_json(
            {"chain": self.chain, "head": self.head, "sequence": self.sequence, "time": self.time}
        ).encode()

    def check(self, key: Ed25519PublicKey) -> bool:
        try:
            key.verify(base64.b64decode(self.signature), self.signed_text())
            return True
        except (InvalidSignature, ValueError):
            return False


def sign(key: Ed25519PrivateKey, chain: str, sequence: int, head: str) -> Anchor:
    unsigned = Anchor(chain, sequence, head, datetime.now(UTC).isoformat(timespec="seconds"), "")
    signature = base64.b64encode(key.sign(unsigned.signed_text())).decode()
    return Anchor(chain, sequence, head, unsigned.time, signature)


def load_private_key(path: str | Path) -> Ed25519PrivateKey:
    key = serialization.load_pem_private_key(Path(path).read_bytes(), password=None)
    assert isinstance(key, Ed25519PrivateKey)
    return key


def load_public_key(path: str | Path) -> Ed25519PublicKey:
    key = serialization.load_pem_public_key(Path(path).read_bytes())
    assert isinstance(key, Ed25519PublicKey)
    return key


def new_key_pair() -> tuple[bytes, bytes]:
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return private, public


def read_anchors(clone: str | Path) -> list[Anchor]:
    path = Path(clone) / FILE
    return [Anchor(**json.loads(line)) for line in path.read_text().splitlines()] if path.exists() else []


async def git(clone: Path, *args: str) -> str:
    p = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(clone),
        "-c",
        "user.name=breakwater",
        "-c",
        "user.email=anchor@localhost",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await p.communicate()
    if p.returncode:
        raise RuntimeError(f"git {args[0]} failed: {err.decode().strip()}")
    return out.decode()


async def _commit_and_push(clone: Path, message: str) -> None:
    await git(clone, "add", FILE)
    if (await git(clone, "status", "--porcelain", "--untracked-files=no")).strip():
        await git(clone, "commit", "--quiet", "-m", message)
    await git(clone, "push", "--quiet", "origin", "HEAD")


async def publish(pool: asyncpg.Pool, key: Ed25519PrivateKey, clone: str | Path) -> list[Anchor]:
    """Sign every chain that moved since its last anchor, commit, push, record it. Returns the new ones.

    What was published before is read from the repository, never from the database: whoever controls the
    database could otherwise claim that everything is published already.
    """
    clone = Path(clone)
    if (await git(clone, "ls-remote", "origin")).strip():  # nothing to pull before the first anchor
        await git(clone, "pull", "--ff-only", "--quiet")
    if (clone / FILE).exists():  # first finish what an earlier, interrupted round left behind
        await _commit_and_push(clone, "Anchors from an interrupted round")
    last: dict[str, Anchor] = {}
    for old in read_anchors(clone):
        if old.check(key.public_key()) and (
            old.chain not in last or old.sequence >= last[old.chain].sequence
        ):
            last[old.chain] = old
    heads = await pool.fetch("SELECT chain_id, sequence, head_hash FROM audit_head ORDER BY chain_id")
    anchors = []
    for h in heads:
        before, head = last.get(h["chain_id"]), h["head_hash"].hex()
        if before and before.sequence > h["sequence"]:
            log.error("chain %s got shorter than its published head: run audit verify", h["chain_id"])
        elif before is None or (before.sequence, before.head) != (h["sequence"], head):
            anchors.append(sign(key, h["chain_id"], h["sequence"], head))
    if not anchors:
        return []
    with (clone / FILE).open("a") as f:
        f.writelines(canonical_json(vars(a)) + "\n" for a in anchors)
    await _commit_and_push(clone, f"Anchor {len(anchors)} chain(s)")
    commit = (await git(clone, "rev-parse", "HEAD")).strip()
    where = (await git(clone, "remote", "get-url", "origin")).strip()
    await pool.executemany(
        "INSERT INTO audit_anchor (chain_id, sequence, head_hash, signature, published_at)"
        " VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",  # only for convenience, see above
        [(a.chain, a.sequence, bytes.fromhex(a.head), a.signature, f"{where}@{commit}") for a in anchors],
    )
    return anchors


async def publish_forever(pool: asyncpg.Pool, key: Ed25519PrivateKey, clone: str | Path) -> None:
    while True:
        try:
            await publish(pool, key, clone)
        except Exception:
            # Keep going: the next round signs the newer heads. The gap shows as a longer unanchored tail.
            log.exception("publishing the audit head failed")
        await asyncio.sleep(EVERY_SECONDS)
