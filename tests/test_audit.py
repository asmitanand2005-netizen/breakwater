import asyncio
import json
import subprocess
import sys
import time

import asyncpg
import pytest
from cryptography.hazmat.primitives.serialization import load_pem_private_key, load_pem_public_key

from breakwater.audit import anchor, chain
from breakwater.audit.verify import verify


@pytest.fixture
async def pool(database):
    async with asyncpg.create_pool(database, max_size=20) as p:
        yield p


@pytest.fixture
def keys():
    private, public = anchor.new_key_pair()
    return load_pem_private_key(private, None), load_pem_public_key(public)


@pytest.fixture
def clones(tmp_path):
    """The gateway's clone and an independent one, of the same bare repository."""
    subprocess.run(["git", "init", "-q", "--bare", tmp_path / "public.git"], check=True)
    for name in ("ours", "theirs"):
        subprocess.run(["git", "clone", "-q", tmp_path / "public.git", tmp_path / name], check=True)
    return tmp_path / "ours", tmp_path / "theirs"


def push_url(clone, *args):
    subprocess.run(["git", "-C", clone, "remote", "set-url", *args], check=True)


def fetch(clone):
    branch = subprocess.run(
        ["git", "-C", clone, "ls-remote", "origin", "refs/heads/*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()[-1]
    subprocess.run(["git", "-C", clone, "fetch", "-q", "origin", branch], check=True)
    subprocess.run(["git", "-C", clone, "reset", "-q", "--hard", "FETCH_HEAD"], check=True)


async def rebuild(pool, name="a"):
    """What an administrator with full database access can do: make every hash fit again."""
    async with pool.acquire() as db, db.transaction():
        previous, n = chain.GENESIS, 0
        for r in await db.fetch(
            "SELECT sequence, event FROM audit_log WHERE chain_id=$1 ORDER BY sequence", name
        ):
            n += 1
            event = chain.canonical_json({**json.loads(r["event"]), "sequence": n})
            h = chain.next_hash(previous, event)
            await db.execute(
                "UPDATE audit_log SET sequence=$2, event=$3, previous_hash=$4, row_hash=$5"
                " WHERE chain_id=$1 AND sequence=$6",
                name, n, event, previous, h, r["sequence"],
            )  # fmt: skip
            previous = h
        await db.execute(
            "UPDATE audit_head SET sequence=$2, head_hash=$3 WHERE chain_id=$1", name, n, previous
        )


async def test_concurrent_appends_make_one_unbroken_chain(pool, database):
    got = await asyncio.gather(*(chain.append(pool, "a", {"n": i}) for i in range(100)))
    assert sorted(got) == list(range(1, 101))
    [r] = await verify(database, [], None)
    assert r.ok and r.rows == 100


@pytest.mark.parametrize(
    ("sql", "row", "words"),
    [
        (
            "UPDATE audit_log SET event = replace(event, '\"n\":3', '\"n\":4') WHERE sequence = 4",
            4,
            "changed",
        ),
        ("DELETE FROM audit_log WHERE sequence = 5", 5, "missing"),
        ("DELETE FROM audit_log WHERE sequence > 7", 8, "stored head"),
        ("UPDATE audit_log SET previous_hash = row_hash WHERE sequence = 6", 6, "link"),
        ("UPDATE audit_head SET sequence = 9", 11, "stored head"),
    ],
)
async def test_verify_names_the_first_broken_row(pool, database, sql, row, words):
    for i in range(10):
        await chain.append(pool, "a", {"n": i})
    await pool.execute(sql)
    [r] = await verify(database, [], None)
    assert (r.first_bad, r.ok) == (row, False) and words in r.problem


async def test_full_rewrite_is_caught_only_by_the_published_head(pool, database, keys, clones):
    private, public = keys
    ours, theirs = clones
    for i in range(10):
        await chain.append(pool, "a", {"n": i})
    assert [x.sequence for x in await anchor.publish(pool, private, ours)] == [10]
    assert await anchor.publish(pool, private, ours) == []  # nothing new
    for i in range(3):
        await chain.append(pool, "a", {"n": i})
    fetch(theirs)
    anchors = anchor.read_anchors(theirs)
    [r] = await verify(database, anchors, public)
    assert r.ok and (r.rows, r.anchored) == (13, 10)

    await pool.execute("UPDATE audit_log SET event = replace(event, '\"n\":3', '\"n\":9') WHERE sequence = 4")
    await rebuild(pool)
    [r] = await verify(database, [], None)
    assert r.ok  # the chain alone cannot tell
    [r] = await verify(database, anchors, public)
    assert not r.ok and "rewritten" in r.problem and r.first_bad == 1


async def test_the_database_cannot_talk_the_publisher_out_of_publishing(pool, database, keys, clones):
    private, public = keys
    ours, _ = clones
    await chain.append(pool, "a", {"n": 1})
    await anchor.publish(pool, private, ours)
    await pool.execute(
        "INSERT INTO audit_anchor SELECT chain_id, 999999999, head_hash, signature, '' FROM audit_anchor"
    )
    await chain.append(pool, "a", {"n": 2})
    assert [x.sequence for x in await anchor.publish(pool, private, ours)] == [2]
    # A line somebody else put into the repository does not count as published either.
    other = load_pem_private_key(anchor.new_key_pair()[0], None)
    with (ours / anchor.FILE).open("a") as f:
        f.write(chain.canonical_json(vars(anchor.sign(other, "a", 999, "00" * 32))) + "\n")
    await chain.append(pool, "a", {"n": 3})
    assert [x.sequence for x in await anchor.publish(pool, private, ours)] == [3]
    # The same length with another content is published too, so the contradiction is on record.
    await pool.execute("UPDATE audit_log SET event = replace(event, '\"n\":3', '\"n\":4') WHERE sequence = 3")
    await rebuild(pool)
    assert [x.sequence for x in await anchor.publish(pool, private, ours)] == [3]


async def test_rows_waiting_long_for_a_head_are_pointed_out(pool, database, keys, clones):
    private, public = keys
    await chain.append(pool, "a", {"n": 1})
    anchors = await anchor.publish(pool, private, clones[0])
    await chain.append(pool, "a", {"n": 2})
    [r] = await verify(database, anchors, public)
    assert 0 <= r.waiting_minutes < 1
    event = await pool.fetchval("SELECT event FROM audit_log WHERE sequence = 2")
    old = json.loads(event) | {"time": "2026-01-01T00:00:00+00:00"}
    await pool.execute("UPDATE audit_log SET event = $1 WHERE sequence = 2", chain.canonical_json(old))
    await rebuild(pool)
    [r] = await verify(database, anchors, public)
    assert r.ok and r.waiting_minutes > 10


async def test_truncating_or_dropping_an_anchored_chain_is_caught(pool, database, keys, clones):
    private, public = keys
    for i in range(10):
        await chain.append(pool, "a", {"n": i})
    anchors = await anchor.publish(pool, private, clones[0])
    await pool.execute("DELETE FROM audit_log WHERE sequence > 6")
    await rebuild(pool)
    [r] = await verify(database, anchors, public)
    assert not r.ok and "cut" in r.problem and r.first_bad == 7
    await pool.execute("DELETE FROM audit_log")
    await pool.execute("DELETE FROM audit_head")
    [r] = await verify(database, anchors, public)
    assert not r.ok and r.chain == "a"


async def test_the_unanchored_tail_is_the_known_gap(pool, database, keys, clones):
    """Rows newer than the last published head can be rewritten unseen. README says so."""
    private, public = keys
    for i in range(5):
        await chain.append(pool, "a", {"n": i})
    anchors = await anchor.publish(pool, private, clones[0])
    await chain.append(pool, "a", {"n": 77})
    await pool.execute("UPDATE audit_log SET event = replace(event, '77', '78') WHERE sequence = 6")
    await rebuild(pool)
    [r] = await verify(database, anchors, public)
    assert r.ok and (r.rows, r.anchored) == (6, 5)


async def test_forged_and_contradicting_anchors(pool, database, keys):
    private, public = keys
    await chain.append(pool, "a", {})
    head = (await pool.fetchval("SELECT head_hash FROM audit_head")).hex()
    other = load_pem_private_key(anchor.new_key_pair()[0], None)
    with pytest.raises(ValueError, match="bad signature"):
        await verify(database, [anchor.sign(other, "a", 1, head)], public)
    [r] = await verify(
        database, [anchor.sign(private, "a", 1, "00" * 32), anchor.sign(private, "a", 1, head)], public
    )
    assert not r.ok and "two different heads" in r.problem


async def test_publishing_goes_on_after_a_failed_push(pool, keys, clones):
    private, _ = keys
    ours, theirs = clones
    await chain.append(pool, "a", {})
    push_url(ours, "--push", "origin", "/nowhere")
    with pytest.raises(RuntimeError):
        await anchor.publish(pool, private, ours)
    assert await pool.fetchval("SELECT count(*) FROM audit_anchor") == 0
    push_url(ours, "--delete", "--push", "origin", "/nowhere")
    assert await anchor.publish(pool, private, ours) == []  # nothing new to sign, but the old one goes out
    fetch(theirs)
    assert {x.sequence for x in anchor.read_anchors(theirs)} == {1}
    await chain.append(pool, "a", {})
    with (ours / anchor.FILE).open("a") as f:  # killed between writing the file and committing it
        head = (await pool.fetchval("SELECT head_hash FROM audit_head")).hex()
        f.write(chain.canonical_json(vars(anchor.sign(private, "a", 2, head))) + "\n")
    await anchor.publish(pool, private, ours)
    fetch(theirs)
    assert {x.sequence for x in anchor.read_anchors(theirs)} == {1, 2}


async def test_other_tenants_do_not_wait_for_a_locked_chain(pool):
    await chain.append(pool, "a", {})
    async with pool.acquire() as db, db.transaction():
        await db.fetchrow("SELECT * FROM audit_head WHERE chain_id = 'a' FOR UPDATE")
        began = time.monotonic()
        await asyncio.wait_for(chain.append(pool, "b", {}), 2)
        assert time.monotonic() - began < 1


async def test_the_commands(pool, database, clones, tmp_path, monkeypatch):
    """keygen, publish and verify as an operator runs them, with exit codes a script can use."""
    ours, theirs = clones
    monkeypatch.setenv("T_DB", database)
    config = tmp_path / "c.toml"
    config.write_text('database_url_env = "T_DB"\n[providers]\n[models]\n')

    async def run(*args):
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "breakwater.cli", "--config", config, "audit", *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        out, _ = await p.communicate()
        return p.returncode, out.decode()

    for i in range(3):
        await chain.append(pool, "a", {"type": "intent", "call_id": f"c{i}"})
    assert (await run("keygen", tmp_path / "k"))[0] == 0
    assert (tmp_path / "k.pem").stat().st_mode & 0o777 == 0o600
    assert (await run("keygen", tmp_path / "k"))[0] != 0  # never overwrites a key
    code, out = await run("publish", "--clone", ours, "--key", tmp_path / "k.pem")
    assert code == 0 and "published a at row 3" in out
    fetch(theirs)
    check = ("verify", "--clone", theirs, "--key", tmp_path / "k.pub.pem")
    code, out = await run(*check)
    assert code == 0 and "3 rows read, 3 covered" in out and "call c1 has no result" in out
    await pool.execute("UPDATE audit_log SET event = replace(event, 'c1', 'c9') WHERE sequence = 2")
    code, out = await run(*check)
    assert code == 1 and "first broken row 2" in out
    code, out = await run("verify", "--clone", tmp_path / "wrong", "--key", tmp_path / "k.pub.pem")
    assert code == 1 and "no published heads" in out
    code, out = await run("verify", "--clone", theirs)  # heads without a key prove nothing
    assert code == 1
