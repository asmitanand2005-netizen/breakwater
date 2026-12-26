"""Signs each chain's head and publishes it in a separate Git repository.

Whoever controls the database can rebuild the whole chain with valid hashes. They cannot change what
was already published, as long as they do not also control that repository and its clones.
"""

import asyncio
import base64
import logging
import os
import secrets
import signal
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import asyncpg
import msgspec
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from breakwater.audit.chain import canonical_json
from breakwater.db import bounded

log = logging.getLogger("breakwater.audit")

EVERY_SECONDS = 300
GIT_SECONDS = 120  # a stalled connection must not stop the rounds after it
FOLDER = "anchors"  # one new file for every round, so publishers never edit the same one
OURS = "refs/breakwater/published"  # in the publisher's clone: the last commit it made
WHO = {"NAME": "breakwater", "EMAIL": "anchor@localhost"}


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


def read_anchors(
    clone: str | Path, key: Ed25519PublicKey, *refs: str, known: Iterable[Anchor] = ()
) -> tuple[list[Anchor], int]:
    """Every head ever committed that this key signed, and how many other lines there were.

    From the history, not from the files: anybody allowed to push can remove them with an ordinary commit.
    Lines without a good signature prove nothing, and must not stop those who have one from being read.
    known: heads whose signature was checked before.
    """
    if not Path(clone).is_dir():
        return [], 0
    if _git(clone, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise ValueError(f"{clone} holds only a part of the history. Run: git fetch --unshallow")
    if not refs and not _git(clone, "for-each-ref", "--count=1", "refs/heads"):
        return [], 0  # nothing was ever committed
    changes = _git(
        clone, "log", "--format=", "-p", "-U0", "--full-history", "--topo-order", "--reverse", "--text",
        "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", *(refs or ["HEAD"]), "--", FOLDER,
    )  # fmt: skip
    known, found = set(known), dict[Anchor, None]()
    others = 0
    for line in changes.split("\n"):
        if not line.startswith("+{"):
            others += line.startswith("+") and not line.startswith("+++ ")
            continue
        try:
            a = msgspec.json.decode(line[1:], type=Anchor)
        except (msgspec.DecodeError, RecursionError):
            others += 1
            continue
        if a in known or a.check(key):
            found[a] = None
        else:
            others += 1
    return list(found), others


def _git(clone: str | Path, *args: str, stdin: str = "", index: str | None = None) -> str:
    who = {f"GIT_{role}_{k}": v for role in ("AUTHOR", "COMMITTER") for k, v in WHO.items()}
    env = os.environ | who | ({"GIT_INDEX_FILE": index} if index else {})
    p = subprocess.Popen(
        ["git", "-C", str(clone), "-c", "log.showRoot=true", *args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, start_new_session=True,
    )  # fmt: skip
    try:
        out, err = p.communicate(stdin.encode(), timeout=GIT_SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)  # with the helpers that git started
        p.wait()
        for pipe in (
            p.stdin,
            p.stdout,
            p.stderr,
        ):  # not read to the end: a helper that got away may hold them
            if pipe:
                pipe.close()
        raise ValueError(f"git {args[0]} in {clone} took over {GIT_SECONDS} s") from None
    if p.returncode:
        raise ValueError(f"git {args[0]} in {clone} failed: {err.decode(errors='replace').strip()}")
    return out.decode(errors="replace")


def _ref(clone: Path, name: str) -> str | None:
    return _git(clone, "for-each-ref", "--format=%(objectname)", name).strip() or None


def _commit(clone: Path, parent: str | None, anchors: list[Anchor]) -> str:
    """A commit that adds one new file to parent. Touches neither the files nor the index of the clone, so
    there is nothing that others can put in the way, and nothing half done to clean up."""
    now = datetime.now(UTC)
    path = f"{FOLDER}/{now:%Y-%m-%d}/{now:%H%M%S}-{secrets.token_hex(4)}.jsonl"
    lines = "".join(canonical_json(vars(a)) + "\n" for a in anchors)
    blob = _git(clone, "hash-object", "-w", "--stdin", stdin=lines).strip()
    with tempfile.TemporaryDirectory() as tmp:
        index = f"{tmp}/index"
        _git(clone, "read-tree", *([parent] if parent else ["--empty"]), index=index)
        _git(clone, "update-index", "--add", "--replace", "--cacheinfo", f"100644,{blob},{path}", index=index)
        tree = _git(clone, "write-tree", index=index).strip()
    message = f"Anchor {len({a.chain for a in anchors})} chain(s)"
    return _git(clone, "commit-tree", tree, "-m", message, *(["-p", parent] if parent else [])).strip()


def _fetch(clone: Path, branch: str) -> str | None:
    """The newest public commit."""
    here = f"refs/remotes/origin/{branch}"
    if not _git(clone, "ls-remote", "origin", f"refs/heads/{branch}").strip():
        return None
    _git(clone, "fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/{branch}:{here}")
    return _ref(clone, here)


async def publish(
    pool: asyncpg.Pool, key: Ed25519PrivateKey, clone: str | Path, checked: set[Anchor] | None = None
) -> list[Anchor]:
    """Sign every chain that moved since its last anchor, commit, push, record it. Returns the new ones.

    What was published before is read from the repository, never from the database: whoever controls the
    database could otherwise claim that everything is published already. checked: kept by the caller from
    round to round, since checking every old signature each time would take longer and longer.
    """
    clone = Path(clone)
    checked = set() if checked is None else checked
    branch = (await asyncio.to_thread(_git, clone, "symbolic-ref", "--short", "HEAD")).strip()
    tip = await asyncio.to_thread(_fetch, clone, branch)
    ours = await asyncio.to_thread(_ref, clone, OURS)
    read = partial(read_anchors, clone, key.public_key(), known=checked)
    public, others = await asyncio.to_thread(read, tip) if tip else ([], 0)
    if others:
        log.warning("%s has %d lines that this key did not sign", clone, others)
    # What could not be pushed earlier, or was taken out by somebody who may rewrite the public history.
    checked.update(public)
    sent, _ = await asyncio.to_thread(read, ours) if ours else ([], 0)
    checked.update(sent)
    there = set(public)
    missing = [a for a in sent if a not in there]
    last: dict[str, Anchor] = {}
    for old in public + missing:
        if old.chain not in last or old.sequence >= last[old.chain].sequence:
            last[old.chain] = old
    heads = await bounded(
        pool.fetch("SELECT chain_id, sequence, head_hash FROM audit_head ORDER BY chain_id")
    )
    anchors = []
    for h in heads:
        before, head = last.get(h["chain_id"]), h["head_hash"].hex()
        if before and before.sequence > h["sequence"]:
            log.error("chain %s got shorter than its published head: run audit verify", h["chain_id"])
        elif before is None or (before.sequence, before.head) != (h["sequence"], head):
            anchors.append(sign(key, h["chain_id"], h["sequence"], head))
    if not missing and not anchors:
        return []
    commit = await asyncio.to_thread(_commit, clone, tip, missing + anchors)
    # Kept before it is pushed: what fails to go out now goes out in the next round.
    await asyncio.to_thread(_git, clone, "update-ref", OURS, commit)
    await asyncio.to_thread(_git, clone, "push", "--quiet", "origin", f"{commit}:refs/heads/{branch}")
    where = (await asyncio.to_thread(_git, clone, "remote", "get-url", "origin")).strip()
    recorded = pool.executemany(
        "INSERT INTO audit_anchor (chain_id, sequence, head_hash, signature, published_at)"
        " VALUES ($1, $2, $3, $4, $5) ON CONFLICT DO NOTHING",  # only for convenience, see above
        [(a.chain, a.sequence, bytes.fromhex(a.head), a.signature, f"{where}@{commit}") for a in anchors],
    )
    await bounded(recorded)
    return anchors


async def publish_forever(pool: asyncpg.Pool, key: Ed25519PrivateKey, clone: str | Path) -> None:
    checked: set[Anchor] = set()
    while True:
        try:
            await publish(pool, key, clone, checked)
        except Exception:
            # Keep going: the next round signs the newer heads. The gap shows as a longer unanchored tail.
            log.exception("publishing the audit head failed")
        await asyncio.sleep(EVERY_SECONDS)
