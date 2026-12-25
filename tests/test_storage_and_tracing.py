"""Key check, usage log and traces against real PostgreSQL and Jaeger (make services)."""

import asyncio
import secrets
import time

import asyncpg
import pytest

from bench.count_traces import count
from breakwater import db
from breakwater.authz import keys
from breakwater.core.errors import GatewayError
from breakwater.db import MIGRATIONS, migrate
from breakwater.telemetry.usage import UsageRow, UsageWriter
from tests.conftest import chat_body, deployment, provider, run_gateway


@pytest.fixture
async def secured(mock, database, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database)
    for p in "ab":
        await mock.set(p, delay_ms=50, chunk_ms=0, chunks=5)
    cfg = {
        "providers": {"a": provider(mock.url, "a"), "b": provider(mock.url, "b")},
        "models": {"chat": [deployment("a", 1), deployment("b", 2)]},
        "cost_weight": 1.0, "database_url_env": "DATABASE_URL",
    }  # fmt: skip
    pool = await asyncpg.create_pool(database, min_size=1, max_size=2)
    async with run_gateway(cfg) as g:
        yield g, pool
    await pool.close()


async def test_migrate_twice_is_harmless(database):
    assert await migrate(database) == []


async def test_keys(secured, mock):
    g, pool = secured
    key = await keys.create_key(pool, "acme")

    async def ask(headers):
        async with mock.http.post(f"{g.url}/v1/chat/completions", json=chat_body(), headers=headers) as r:
            return r.status

    assert await ask({}) == 401
    assert await ask({"Authorization": "Bearer bw-wrong"}) == 401
    assert await ask({"Authorization": f"Bearer {key}"}) == 200
    assert key.encode() not in b"".join(r["key_hash"] for r in await pool.fetch("SELECT * FROM api_key"))
    await pool.execute("UPDATE api_key SET revoked_at = now()")
    assert await ask({"Authorization": f"Bearer {key}"}) == 200  # cached for up to a minute, as documented
    keys_seen = g.app.worker.rest._authenticate.__self__._cache
    keys_seen.clear()
    assert await ask({"Authorization": f"Bearer {key}"}) == 401


async def test_usage_rows(secured, mock):
    g, pool = secured
    auth = {"Authorization": f"Bearer {await keys.create_key(pool, 'acme')}"}
    url = f"{g.url}/v1/chat/completions"
    async with mock.http.post(url, json=chat_body(), headers=auth) as r:
        rid = r.headers["x-request-id"]
    async with mock.http.post(url, json=chat_body(stream=True), headers=auth) as r:
        await r.read()
    await mock.set("a", fault="400")
    async with mock.http.post(url, json=chat_body(), headers=auth) as r:
        assert r.status == 400
    await asyncio.sleep(1.5)
    rows = await pool.fetch("SELECT * FROM usage ORDER BY id")
    assert [(r["status"], r["stream"], r["tokens_in"], r["tokens_out"]) for r in rows] == [
        ("ok", False, 2, 5), ("ok", True, 2, 5), ("invalid_request_error", False, 0, 0),
    ]  # fmt: skip
    first = rows[0]
    assert (first["request_id"], first["tenant"], first["provider"]) == (rid, "acme", "a")
    assert first["cost"] == pytest.approx(7e-6)
    assert 0 <= first["overhead_ms"] < 25  # the mock's 50 ms is not counted as ours


async def test_one_request_is_one_connected_trace_in_jaeger(mock):
    """A failover request: two attempts, all under one root."""
    from opentelemetry import trace

    await mock.set("a", fault="500")
    await mock.set("b", delay_ms=0, chunk_ms=0)
    cfg = {
        "providers": {"a": provider(mock.url, "a"), "b": provider(mock.url, "b")},
        "models": {"chat": [deployment("a", 1), deployment("b", 2)]},
        "cost_weight": 1.0,
        "tracing": {"endpoint": "http://127.0.0.1:54318"},
    }
    trace_id = secrets.token_hex(16)
    parent = {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"}
    async with run_gateway(cfg) as g:
        async with mock.http.post(
            f"{g.url}/v1/chat/completions", json=chat_body(stream=True), headers=parent
        ) as r:
            assert r.status == 200 and b"[DONE]" in await r.read()
        await asyncio.to_thread(trace.get_tracer_provider().force_flush)
    for _ in range(20):
        async with mock.http.get(f"http://127.0.0.1:56686/api/v3/traces/{trace_id}") as r:
            if r.status == 200:
                doc = await r.json()
                spans = [
                    s for rs in doc["result"]["resourceSpans"] for ss in rs["scopeSpans"] for s in ss["spans"]
                ]
                if len(spans) >= 7:
                    break
        await asyncio.sleep(0.25)
    names = sorted(s["name"] for s in spans)
    assert names == ["POST /v1/chat/completions", "authentication", "chat mock", "chat mock", "routing",
                     "routing", "streaming"]  # fmt: skip
    root = next(s for s in spans if s["name"].startswith("POST"))
    assert all(s["parentSpanId"] == root["spanId"] for s in spans if s is not root)
    failed, good = sorted(
        (s for s in spans if s["name"] == "chat mock"), key=lambda s: s["startTimeUnixNano"]
    )
    attr = lambda s: {a["key"]: next(iter(a["value"].values())) for a in s["attributes"]}  # noqa: E731
    assert attr(failed)["error.type"] == "500" and attr(good)["gen_ai.operation.name"] == "chat"
    assert "gen_ai.response.time_to_first_chunk" in attr(good)
    assert (await asyncio.to_thread(count, "breakwater", "http://127.0.0.1:56686"))["traces"] >= 1


def row(i, **kw):
    fields = dict(request_id=str(i), tenant="t", model="m", provider="p", tokens_in=1, tokens_out=1,
                  estimated=False, cost=0.0, overhead_ms=None, status="ok", stream=False)  # fmt: skip
    return UsageRow(**fields | kw)


async def test_one_bad_usage_row_costs_only_itself(database):
    async with asyncpg.create_pool(database, min_size=1, max_size=2) as pool:
        w = UsageWriter(pool)
        w.start()
        for i in range(50):
            w.add(row(i))
        w.add(row("nul", model="a\0b"))
        w.add(row("big", tokens_in=2**70))
        w.add(row("many", tokens_in=2**40))
        await asyncio.sleep(1.3)
        for i in range(50, 100):  # the writer is still alive
            w.add(row(i))
        await w.close()
        assert await pool.fetchval("SELECT count(*) FROM usage") == 101 and w.dropped == 2


async def test_closing_during_a_flush_loses_nothing(database):
    async with asyncpg.create_pool(database, min_size=1, max_size=3) as pool:
        w = UsageWriter(pool)
        w.start()
        async with pool.acquire() as db, db.transaction():
            await db.execute("LOCK TABLE usage IN ACCESS EXCLUSIVE MODE")
            for i in range(100):
                w.add(row(i))
            await asyncio.sleep(1.2)  # the flush now waits for the lock
            closing = asyncio.create_task(w.close())
            await asyncio.sleep(0.2)
            for i in range(100, 150):  # requests that finish while the last flush is running
                w.add(row(i))
        await closing
        assert await pool.fetchval("SELECT count(*) FROM usage") == 150


async def test_cut_streams_are_counted_with_an_estimate_and_unknown_models_are_not_stored(secured, mock):
    g, pool = secured
    auth = {"Authorization": f"Bearer {await keys.create_key(pool, 'acme')}"}
    url = f"{g.url}/v1/chat/completions"
    await mock.set("a", delay_ms=0, chunk_ms=20, chunks=500)
    async with mock.http.post(url, json=chat_body(stream=True), headers=auth) as r:
        await asyncio.sleep(0.5)
        r.close()
    async with mock.http.post(url, json=chat_body("a\0b"), headers=auth) as r:
        assert r.status == 404
    await asyncio.sleep(1.5)
    cut, unknown = await pool.fetch("SELECT * FROM usage ORDER BY id")
    assert cut["status"] == "client_closed" and cut["estimated"] and cut["tokens_out"] > 5 and cut["cost"] > 0
    assert unknown["model"] == "(unknown)"


async def test_rows_survive_a_failed_flush(database):
    async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:
        w = UsageWriter(pool)
        for i in range(10):
            w.add(row(i))
        good, w._pool = w._pool, asyncpg.create_pool("postgresql://x@127.0.0.1:1/x", min_size=0)
        await w.flush()  # nothing is listening there
        w._pool = good
        await w.flush()
        await w.flush()
        assert await pool.fetchval("SELECT count(*) FROM usage") == 10


async def test_a_connection_lost_after_the_commit_does_not_store_rows_twice(database):
    async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:

        class Breaks:
            def __init__(self):
                self.inner = pool.acquire()

            async def __aenter__(self):
                return await self.inner.__aenter__()

            async def __aexit__(self, *exc):
                await self.inner.__aexit__(*exc)
                if exc[0] is None:
                    raise ConnectionResetError

        class Pool:
            acquire = staticmethod(lambda timeout: Breaks())

        w = UsageWriter(Pool())
        for i in range(10):
            w.add(row(i))
        await w.flush()
        await w.flush()
        assert await pool.fetchval("SELECT count(*) FROM usage") == 10


async def test_a_stuck_database_does_not_hang_the_key_check(database, monkeypatch):
    """The connection stays open and nothing comes back, so even cancelling the query gets no answer."""
    monkeypatch.setattr(db, "TIMEOUT_SECONDS", 0.5)
    passing = asyncio.Event()
    passing.set()
    writers = []

    async def pipe(reader, writer):
        while data := await reader.read(65536):
            await passing.wait()
            writer.write(data)

    async def proxy(reader, writer):
        up_reader, up_writer = await asyncio.open_connection("127.0.0.1", 55432)
        writers.extend([writer, up_writer])
        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer), return_exceptions=True)

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    pool = await asyncpg.create_pool(database.replace("55432", str(port)), min_size=2, max_size=2)
    store = keys.KeyStore(pool)
    with pytest.raises(GatewayError) as e:
        await store.tenant("Bearer wrong")
    assert e.value.status == 401
    passing.clear()
    began = time.monotonic()
    got = await asyncio.gather(*(store.tenant("Bearer wrong") for _ in range(8)), return_exceptions=True)
    assert [x.status for x in got] == [503] * 8 and time.monotonic() - began < 1.5
    passing.set()
    pool.terminate()
    for w in writers:
        w.close()
    server.close()


async def test_migrating_a_database_from_before_the_estimates(database):
    conn = await asyncpg.connect(database)
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    first = (MIGRATIONS / "001_gateway.sql").read_text()
    await conn.execute(first)
    await conn.execute("CREATE TABLE schema_migration (name text PRIMARY KEY)")
    await conn.execute("INSERT INTO schema_migration VALUES ('001_gateway.sql')")
    assert "002_usage_estimates.sql" in await migrate(database)
    async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:
        w = UsageWriter(pool)
        w.add(row(1))
        await w.close()
        assert await pool.fetchval("SELECT count(*) FROM usage") == 1
    await conn.close()
