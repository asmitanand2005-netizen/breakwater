"""Signs each chain's head and publishes it in a separate Git repository.

Whoever controls the database can rebuild the whole chain with valid hashes. They cannot change what
was already published, as long as they do not also control that repository and its clones.
"""

import asyncio
import base64
import logging
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import asyncpg
import msgspec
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


def read_anchors(clone: str | Path, key: Ed25519PublicKey) -> tuple[list[Anchor], int]:
    """Every head ever committed that this key signed, and how many other lines there were.

    From the history, not from the file: anybody allowed to push can remove lines with an ordinary commit.
    Lines without a good signature prove nothing, and must not stop those who have one from being read.
    """
    if not Path(clone).is_dir():
        return [], 0
    if _git(clone, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise ValueError(f"{clone} holds only a part of the history. Run: git fetch --unshallow")
    if not _git(clone, "for-each-ref", "refs/heads", "refs/remotes").strip():
        return [], 0  # nothing was ever committed
    log_ = _git(
        clone, "log", "--format=", "-p", "-U0", "-m", "--full-history", "--reverse", "--text", "--no-color",
        "--no-ext-diff", "--no-textconv", "--no-renames", "HEAD", "--", FILE,
    )  # fmt: skip
    found: dict[Anchor, None] = {}
    others = 0
    for line in log_.split("\n"):
        if not line.startswith("+") or line.startswith("+++ "):
            continue
        try:
            a = msgspec.json.decode(line[1:], type=Anchor)
        except msgspec.DecodeError:
            others += 1
            continue
        if a not in found:  # a merge shows its lines once per parent
            if a.check(key):
                found[a] = None
            else:
                others += 1
    return list(found), others


def _git(clone: str | Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(clone), *args], capture_output=True)
    if p.returncode:
        raise ValueError(f"cannot read {clone}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode(errors="replace")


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


async def publish(pool: asyncpg.Pool, key: Ed25519PrivateKey, clone: str | Path) -> list[Anchor]:
    """Sign every chain that moved since its last anchor, commit, push, record it. Returns the new ones.

    What was published before is read from the repository, never from the database: whoever controls the
    database could otherwise claim that everything is published already.
    """
    clone = Path(clone)
    # An interrupted round may have left half a line. What was not committed is signed again below.
    if await git(clone, "ls-files", FILE):
        await git(clone, "checkout", "HEAD", "--", FILE)
    else:
        (clone / FILE).unlink(missing_ok=True)
    if (await git(clone, "ls-remote", "origin")).strip():  # nothing to pull before the first anchor
        await git(clone, "fetch", "--quiet", "origin")
        try:
            # What could not be pushed earlier goes on top of what others pushed since. If somebody
            # rewrote the public history, this also puts back what they took out.
            await git(clone, "rebase", "--quiet", "--no-fork-point", "@{upstream}")
        except RuntimeError:
            await git(clone, "rebase", "--abort")
            raise
    published, others = await asyncio.to_thread(read_anchors, clone, key.public_key())
    if others:
        log.warning("%s has %d lines that this key did not sign", clone, others)
    last: dict[str, Anchor] = {}
    for old in published:
        if old.chain not in last or old.sequence >= last[old.chain].sequence:
            last[old.chain] = old
    heads = await pool.fetch("SELECT chain_id, sequence, head_hash FROM audit_head ORDER BY chain_id")
    anchors = []
    for h in heads:
        before, head = last.get(h["chain_id"]), h["head_hash"].hex()
        if before and before.sequence > h["sequence"]:
            log.error("chain %s got shorter than its published head: run audit verify", h["chain_id"])
        elif before is None or (before.sequence, before.head) != (h["sequence"], head):
            anchors.append(sign(key, h["chain_id"], h["sequence"], head))
    if anchors:
        with (clone / FILE).open("a") as f:
            f.writelines(canonical_json(vars(a)) + "\n" for a in anchors)
        await git(clone, "add", FILE)
        await git(clone, "commit", "--quiet", "-m", f"Anchor {len(anchors)} chain(s)", "--", FILE)
    if anchors or published:
        await git(clone, "push", "--quiet", "origin", "HEAD")  # also what an earlier round could not push
    if not anchors:
        return []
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
