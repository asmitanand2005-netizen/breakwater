import asyncio
import json
import secrets
import shutil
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


def run_git(*args):
    subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@x", *args], check=True)


def commit(clone, push=False):
    run_git("-C", clone, "add", "-A")
    run_git("-C", clone, "commit", "-qm", "x")
    if push:
        run_git("-C", clone, "push", "-q", "origin", "HEAD")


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
    anchors, others = anchor.read_anchors(theirs, public)
    assert others == 0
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
    ours, theirs = clones
    await chain.append(pool, "a", {"n": 1})
    await anchor.publish(pool, private, ours)
    await pool.execute(
        "INSERT INTO audit_anchor SELECT chain_id, 999999999, head_hash, signature, '' FROM audit_anchor"
    )
    await chain.append(pool, "a", {"n": 2})
    assert [x.sequence for x in await anchor.publish(pool, private, ours)] == [2]
    # A line somebody else put into the repository does not count as published either.
    other = load_pem_private_key(anchor.new_key_pair()[0], None)
    fetch(theirs)
    forged = chain.canonical_json(vars(anchor.sign(other, "a", 999, "00" * 32)))
    nested = '{"x":' * 100_000 + "0" + "}" * 100_000
    (theirs / anchor.FOLDER / "x.jsonl").write_text(f"{forged}\nhalf a li\n{nested}\n")
    commit(theirs, push=True)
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
    await chain.append(pool, "a", {"n": 3})  # its head covers the row before it, too
    anchors += await anchor.publish(pool, private, clones[0])
    [r] = await verify(database, anchors, public)
    assert r.ok and r.waiting_minutes == 0


async def test_a_chain_that_never_got_a_head_is_pointed_out(pool, database, keys, clones):
    private, public = keys
    await chain.append(pool, "a", {"n": 1})
    anchors = await anchor.publish(pool, private, clones[0])
    await chain.append(pool, "b", {"n": 1})
    event = json.loads(await pool.fetchval("SELECT event FROM audit_log WHERE chain_id = 'b'"))
    old = chain.canonical_json(event | {"time": "2026-01-01T00:00:00+00:00"})
    await pool.execute("UPDATE audit_log SET event = $1 WHERE chain_id = 'b'", old)
    await rebuild(pool, "b")
    a, b = await verify(database, anchors, public)
    assert a.waiting_minutes == 0 and b.ok and b.waiting_minutes > 10
    a, b = await verify(database, [], None)  # nobody publishes here
    assert b.waiting_minutes == 0


async def test_heads_removed_by_an_ordinary_push_still_count(pool, database, keys, clones, tmp_path):
    private, public = keys
    ours, theirs = clones
    for i in range(5):
        await chain.append(pool, "a", {"n": i})
    await anchor.publish(pool, private, ours)
    fetch(theirs)
    # A branch that never had the file takes the old one over, so nothing on it ever removes a line.
    branch = (theirs / ".git/HEAD").read_text().strip().removeprefix("ref: refs/heads/")
    run_git("-C", theirs, "checkout", "-q", "--orphan", "clean")
    run_git("-C", theirs, "rm", "-rqf", ".")
    (theirs / ".gitattributes").write_text("* binary\n")
    commit(theirs)
    run_git("-C", theirs, "merge", "-q", "-s", "ours", "--allow-unrelated-histories", "-m", "tidy", branch)
    run_git("-C", theirs, "push", "-q", "origin", f"HEAD:{branch}")
    assert not (theirs / anchor.FOLDER).exists()
    assert [a.sequence for a in anchor.read_anchors(theirs, public)[0]] == [5]
    await pool.execute("UPDATE audit_log SET event = replace(event, '\"n\":3', '\"n\":9') WHERE sequence = 4")
    await rebuild(pool)
    await anchor.publish(pool, private, ours)  # the new head goes out beside the old one
    run_git("-C", theirs, "checkout", "-q", branch)
    fetch(theirs)
    anchors, others = anchor.read_anchors(theirs, public)
    assert [a.sequence for a in anchors] == [5, 5] and others == 0
    [r] = await verify(database, anchors, public)
    assert not r.ok and "two different heads" in r.problem

    shallow = tmp_path / "shallow"
    run_git("clone", "-q", "--depth", "1", f"file://{tmp_path}/public.git", shallow)
    with pytest.raises(ValueError, match="part of the history"):
        anchor.read_anchors(shallow, public)


def replace_with_file(clone):
    shutil.rmtree(clone / anchor.FOLDER)
    (clone / anchor.FOLDER).write_text("x")


def replace_with_link(clone):
    shutil.rmtree(clone / anchor.FOLDER)
    (clone / anchor.FOLDER).symlink_to("..")


def ignore(clone):
    (clone / ".gitignore").write_text("*\n")


@pytest.mark.parametrize("change", [replace_with_file, replace_with_link, ignore, None])
async def test_publishing_survives_what_others_push(pool, keys, clones, change):
    private, public = keys
    ours, theirs = clones
    await chain.append(pool, "a", {})
    await anchor.publish(pool, private, ours)
    fetch(theirs)
    push_url(ours, "--push", "origin", "/nowhere")
    await chain.append(pool, "a", {})
    with pytest.raises(ValueError):
        await anchor.publish(pool, private, ours)
    push_url(ours, "--delete", "--push", "origin", "/nowhere")
    if change:
        change(theirs)
        run_git("-C", theirs, "add", "-Af")
        commit(theirs, push=True)
    else:  # a second publisher with the same key
        assert [a.sequence for a in await anchor.publish(pool, private, theirs)] == [2]
    (ours / ".git/index.lock").touch()  # left by somebody's interrupted git command
    await chain.append(pool, "a", {})
    await anchor.publish(pool, private, ours)
    fetch(theirs)
    assert {a.sequence for a in anchor.read_anchors(theirs, public)[0]} == {1, 2, 3}
    # Somebody who may force-push drops the newest heads. Our clone still has them and puts them back.
    run_git("-C", theirs, "reset", "-q", "--hard", "HEAD~1")
    run_git("-C", theirs, "push", "-q", "--force", "origin", "HEAD")
    assert await anchor.publish(pool, private, ours) == []
    fetch(theirs)
    assert {a.sequence for a in anchor.read_anchors(theirs, public)[0]} == {1, 2, 3}


@pytest.mark.parametrize(
    "event", ["{}", '"x"', "no json", '{"time":"yesterday"}', '{"time":"2026-12-25T10:00:00"}']
)
async def test_a_rewritten_row_may_hold_anything(pool, database, event):
    await chain.append(pool, "a", {})
    row_hash = chain.next_hash(chain.GENESIS, event)
    await pool.execute("UPDATE audit_log SET event = $1, row_hash = $2", event, row_hash)
    await pool.execute("UPDATE audit_head SET head_hash = $1", row_hash)
    [r] = await verify(database, [], None)
    assert r.first_bad == 1 and "not something the gateway wrote" in r.problem


async def test_old_heads_do_not_slow_publishing_down(pool, keys, clones, monkeypatch):
    private, _ = keys
    ours, _ = clones
    many = [anchor.sign(private, f"t{i}", 1, "00" * 32) for i in range(6000)]
    commit_id = anchor._commit(ours, None, many)
    branch = (ours / ".git/HEAD").read_text().strip().removeprefix("ref: ")
    run_git("-C", ours, "push", "-q", "origin", f"{commit_id}:{branch}")
    run_git("-C", ours, "update-ref", anchor.OURS, commit_id)
    checks = []
    check = anchor.Anchor.check
    monkeypatch.setattr(anchor.Anchor, "check", lambda a, key: checks.append(a) or check(a, key))
    checked = set()
    began = time.monotonic()
    for _ in range(2):
        await chain.append(pool, "a", {})
        assert len(await anchor.publish(pool, private, ours, checked)) == 1
    assert time.monotonic() - began < 6  # comparing every head with every other took 40 s
    assert len(checks) == 6001  # each signature once


async def test_the_first_commit_is_read_whatever_git_is_set_to(pool, keys, clones):
    private, public = keys
    ours, _ = clones
    await chain.append(pool, "a", {})
    assert len(await anchor.publish(pool, private, ours)) == 1
    run_git("-C", ours, "config", "log.showRoot", "false")
    assert await anchor.publish(pool, private, ours) == []


def test_a_helper_that_got_away_does_not_hold_us_up(clones, monkeypatch):
    monkeypatch.setattr(anchor, "GIT_SECONDS", 0.5)
    began = time.monotonic()
    with pytest.raises(ValueError, match="took over"):
        anchor._git(clones[0], "-c", "alias.zz=!setsid sleep 12", "zz")
    assert time.monotonic() - began < 8


async def test_publishing_survives_tags_and_stalled_connections(pool, keys, clones, tmp_path, monkeypatch):
    private, public = keys
    ours, theirs = clones
    await chain.append(pool, "a", {})
    await anchor.publish(pool, private, ours)
    fetch(theirs)
    run_git("-C", theirs, "tag", "v1")
    run_git("-C", theirs, "push", "-q", "origin", "v1")
    await chain.append(pool, "a", {})
    await anchor.publish(pool, private, ours)
    run_git("-C", theirs, "push", "-q", "origin", ":v1")
    run_git("-C", theirs, "tag", "-d", "v1")
    run_git("-C", theirs, "tag", "v1/rc")
    run_git("-C", theirs, "push", "-q", "origin", "v1/rc")
    await chain.append(pool, "a", {})
    assert [a.sequence for a in await anchor.publish(pool, private, ours)] == [3]
    monkeypatch.setattr(anchor, "GIT_SECONDS", 0.5)
    host = f"{secrets.token_hex(8)}.invalid"  # the search below sees the whole machine
    run_git("-C", ours, "config", "core.sshCommand", "sleep 30;")
    run_git("-C", ours, "remote", "set-url", "origin", f"ssh://{host}/x")
    with pytest.raises(ValueError, match=r"took over 0\.5 s"):
        await anchor.publish(pool, private, ours)
    # Its helpers are stopped too. They would otherwise pile up, round after round.
    left = await asyncio.create_subprocess_exec("pgrep", "-f", f"sleep 30; .*{host}")
    assert await left.wait() == 1  # none


async def test_publishing_does_not_wait_for_a_stuck_database(pool, keys, clones, monkeypatch):
    await chain.append(pool, "a", {})
    monkeypatch.setattr("breakwater.db.TIMEOUT_SECONDS", 0.5)
    async with pool.acquire() as c, c.transaction():
        await c.execute("LOCK TABLE audit_head")
        with pytest.raises(TimeoutError, match="does not answer"):
            await asyncio.wait_for(anchor.publish(pool, keys[0], clones[0]), 30)
    async with pool.acquire() as c, c.transaction():
        await c.execute("LOCK TABLE audit_anchor")
        with pytest.raises(TimeoutError, match="does not answer"):
            await asyncio.wait_for(anchor.publish(pool, keys[0], clones[0]), 30)
    assert await anchor.publish(pool, keys[0], clones[0]) == []  # it went out before


async def test_publish_forever_goes_on_and_remembers(monkeypatch):
    rounds = []

    async def publish(pool, key, clone, checked):
        rounds.append(checked)
        if len(rounds) == 1:
            raise OSError("the network is down")
        if len(rounds) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(anchor, "publish", publish)
    monkeypatch.setattr(anchor, "EVERY_SECONDS", 0)
    with pytest.raises(asyncio.CancelledError):
        await anchor.publish_forever(None, None, "x")
    assert rounds[0] is rounds[1] is rounds[2]


async def test_a_chain_that_got_shorter_is_not_published(pool, keys, clones, caplog):
    private, _ = keys
    for _ in range(3):
        await chain.append(pool, "a", {})
    await anchor.publish(pool, private, clones[0])
    await pool.execute("DELETE FROM audit_log WHERE sequence > 2")
    await rebuild(pool)
    assert await anchor.publish(pool, private, clones[0]) == []
    assert "got shorter" in caplog.text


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
    private, public = keys
    ours, theirs = clones
    await chain.append(pool, "a", {})
    push_url(ours, "--push", "origin", "/nowhere")
    with pytest.raises(ValueError):
        await anchor.publish(pool, private, ours)
    assert await pool.fetchval("SELECT count(*) FROM audit_anchor") == 0
    push_url(ours, "--delete", "--push", "origin", "/nowhere")
    assert await anchor.publish(pool, private, ours) == []  # nothing new to sign, but the old one goes out
    fetch(theirs)
    assert {x.sequence for x in anchor.read_anchors(theirs, public)[0]} == {1}
    await chain.append(pool, "a", {})
    await anchor.publish(pool, private, ours)
    fetch(theirs)
    assert {x.sequence for x in anchor.read_anchors(theirs, public)[0]} == {1, 2}
    assert anchor.read_anchors(theirs, public)[1] == 0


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
    assert code == 1 and "without --key" in out
    await chain.append(pool, "a", {})
    event = json.loads(await pool.fetchval("SELECT event FROM audit_log WHERE sequence = 4"))
    old = chain.canonical_json(event | {"time": "2026-01-01T00:00:00+00:00"})
    await pool.execute("UPDATE audit_log SET event = replace(event, 'c9', 'c1') WHERE sequence = 2")
    await pool.execute("UPDATE audit_log SET event = $1 WHERE sequence = 4", old)
    await rebuild(pool)
    (theirs / anchor.FOLDER / "x").write_text("half a li\n")
    commit(theirs)
    code, out = await run(*check)
    assert code == 0 and "WARNING: row 4 has waited" in out and "WARNING: 1 lines" in out
