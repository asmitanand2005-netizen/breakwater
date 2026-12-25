"""Many requests at once, slow answers, slow readers: where one party can get in another's way."""

import asyncio
import contextlib
import json
import time

import asyncpg
import grpc
import pytest
from aiohttp import web

from breakwater.authz import keys
from breakwater.config import Config, build_models
from breakwater.routing.health import Health
from breakwater.telemetry.usage import UsageWriter
from breakwater.v1 import gateway_pb2 as pb
from breakwater.v1 import gateway_pb2_grpc as rpc
from tests.conftest import chat_body, deployment, free_port, provider, run_gateway
from tests.test_gateway_rest import ask
from tests.test_parity import pb_request
from tests.test_storage_and_tracing import row


def config(url, only_a=False, **kw):
    a, b = (
        {k: v for k, v in kw.items() if k.endswith("timeout")},
        {k: v for k, v in kw.items() if "timeout" not in k},
    )
    return {
        "providers": {p: provider(url, p, **a) for p in "ab"},
        "models": {"chat": [deployment("a", 1), deployment("b", 2)][: 1 if only_a else 2]},
        "cost_weight": 1.0,
    } | b


@contextlib.asynccontextmanager
async def upstream(handler):
    """A provider with any behaviour the mock does not have."""
    app = web.Application()
    app.router.add_post("/{tail:.*}", handler)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}"
    await runner.cleanup()


# --- rate limits ---


@pytest.mark.parametrize("retry_after", ["0", None, "0.3"])
async def test_a_rate_limited_provider_costs_nobody_an_answer(two, mock, retry_after):
    await mock.set("a", fault="429", delay_ms=200, **({"retry_after": retry_after} if retry_after else {}))
    await mock.set("b", delay_ms=50, chunk_ms=0)
    asked = []
    for i in range(400):  # 200 a second: far more than the retry budget earns
        asked.append(asyncio.create_task(ask(two, mock, stream=i % 4 == 0)))
        await asyncio.sleep(0.005)
    codes = [(await t)[0] for t in asked]
    counts = (await mock.stats())["counts"]
    assert codes.count(200) == 400
    assert counts["a.429"] < 150  # and it is left alone in between
    assert two.gateway._budget.balance > 20  # which is still there for real failures


async def test_a_burst_of_rate_limits_does_not_need_the_retry_budget(two, mock):
    await mock.set("a", fault="429", delay_ms=200)
    codes = await asyncio.gather(*(ask(two, mock) for _ in range(100)))
    assert [c[0] for c in codes] == [200] * 100
    assert two.gateway._budget.balance > 24


def test_avoidance_grows_with_repeated_refusals_and_ends_with_an_answer():
    h = Health()
    lengths = []
    now = 100.0
    for _ in range(7):
        h.rate_limited(now, 0)
        h.rate_limited(now + 0.1, 0)  # sent at the same time as the first: does not count again
        lengths.append(h.avoid_until - now)
        now = h.avoid_until
    assert lengths == [1, 2, 4, 8, 16, 30, 30]
    h.answered()
    h.rate_limited(now, 0)
    assert h.avoid_until - now == 1


async def test_our_own_cap_moves_requests_on(mock):
    for p in "ab":
        await mock.set(p, delay_ms=0)
    cfg = config(mock.url)
    cfg["models"]["chat"][0]["rpm"] = 2
    cfg["models"]["same-model"] = [deployment("a", 1, rpm=2)]
    async with run_gateway(cfg) as g:
        assert [(await ask(g, mock))[0] for _ in range(5)] == [200] * 5
        counts = (await mock.stats())["counts"]
        assert (counts["a.ok"], counts["b.ok"]) == (2, 3)
        assert (await ask(g, mock, "same-model"))[0] == 503  # another name does not double the cap


def test_the_cap_is_split_between_workers_and_shared_between_names():
    def build(rpm, other, workers=4):
        cfg = {"providers": {"a": provider("http://x", "a")}, "workers": workers,
               "models": {"m": [deployment("a", rpm=rpm)], "n": [deployment("a", rpm=other)]}}  # fmt: skip
        import msgspec

        return build_models(msgspec.convert(cfg, Config))

    models = build(40, 40)
    assert models["m"][0].health is models["n"][0].health and models["m"][0].health.quota._rpm == 10
    with pytest.raises(ValueError, match="different rpm"):
        build(40, 20)


# --- slow answers ---


async def test_long_answers_do_not_switch_a_provider_off(mock):
    async def slow(r):
        body = await r.json()
        if "long" in body["messages"][0]["content"]:
            await asyncio.sleep(3)
        return web.json_response(
            {"id": "x", "object": "chat.completion", "created": 1, "model": "m", "choices": []}
        )

    async with upstream(slow) as url, run_gateway(config(url, answer_timeout=0.4)) as g:
        long = {"model": "chat", "messages": [{"role": "user", "content": "long"}]}

        async def answer(body, who):
            async with mock.http.post(
                f"{g.url}/v1/chat/completions", json=body, headers={"Authorization": who}
            ) as r:
                return r.status

        async def by_name(authorization):
            return authorization

        g.app.worker.rest._authenticate = by_name
        assert set(await asyncio.gather(*(answer(long, "ann") for _ in range(12)))) == {504}
        assert [await answer(chat_body(), "bob") for _ in range(10)] == [200] * 10
        assert [await answer(chat_body(), "ann") for _ in range(10)] == [200] * 10


@pytest.mark.parametrize("send", [b"", b": still working\n\n"])
async def test_first_byte_timeout_counts_until_a_real_event(mock, send):
    async def quiet(r):
        resp = web.StreamResponse()
        await resp.prepare(r)
        for _ in range(100):
            if send:
                await resp.write(send)
            await asyncio.sleep(0.05)
        return resp

    async with upstream(quiet) as url:
        cfg = config(url, first_byte_timeout=0.4, idle_timeout=10)
        cfg["providers"]["b"] = provider(mock.url, "b")
        await mock.set("b", delay_ms=0, chunk_ms=0)
        async with run_gateway(cfg) as g:
            status, _, _, took = await ask(g, mock, stream=True)
            assert status == 200 and 0.4 <= took < 1.5


async def test_an_answer_may_take_longer_than_the_first_byte_of_a_stream(mock):
    await mock.set("a", delay_ms=600)
    async with run_gateway(config(mock.url, only_a=True, first_byte_timeout=0.2, idle_timeout=0.2)) as g:
        assert (await ask(g, mock))[0] == 200


# --- one tenant against the others ---


async def test_a_tenant_can_only_hold_so_many_requests(mock):
    await mock.set("a", delay_ms=500, chunk_ms=0)
    async with run_gateway(config(mock.url, only_a=True, tenant_concurrency=5)) as g:

        async def by_name(authorization):
            return authorization

        g.app.worker.rest._authenticate = by_name

        async def one(who, stream):
            async with mock.http.post(
                f"{g.url}/v1/chat/completions", json=chat_body(stream=stream), headers={"Authorization": who}
            ) as r:
                return r.status, (await r.read()), r.headers.get("Retry-After")

        got = await asyncio.gather(*(one("ann", i % 2 == 0) for i in range(12)), one("bob", False))
        assert got[-1][0] == 200
        refused = [x for x in got if x[0] == 429]
        assert len(refused) == 7 and b"too_many_open_requests" in refused[0][1] and refused[0][2] == "1"
        assert g.gateway._open == {}  # every ending gives the place back
        await mock.set("a", fault="500")
        await asyncio.gather(*(one("ann", i % 2 == 0) for i in range(8)))
        assert g.gateway._open == {}


async def endless(r):
    resp = web.StreamResponse()
    await resp.prepare(r)
    chunk = {"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "m",
             "choices": [{"index": 0, "delta": {"content": "z" * 50_000}}]}  # fmt: skip
    while True:
        await resp.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")


@pytest.mark.parametrize("over", ["rest", "grpc"])
async def test_an_unread_stream_is_dropped(over, monkeypatch):
    monkeypatch.setattr(f"breakwater.transport.{over}.WRITE_SECONDS", 0.5)
    async with upstream(endless) as url, run_gateway(config(url, only_a=True)) as g:
        rows = []
        ended = asyncio.Event()
        monkeypatch.setattr(g.gateway, "_record", lambda r: (rows.append(r), ended.set()))
        if over == "grpc":
            ch = grpc.aio.insecure_channel(g.grpc)
            call = rpc.GatewayServiceStub(ch).StreamChatCompletion(
                pb.StreamChatCompletionRequest(request=pb_request({}))
            )
            await call.read()
        else:
            body = json.dumps(chat_body(stream=True)).encode()
            port = int(g.url.rsplit(":", 1)[1])
            _, writer = await asyncio.open_connection("127.0.0.1", port, limit=1024)
            writer.write(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n")
            writer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        await asyncio.wait_for(ended.wait(), 10)
        assert rows[0].status == "client_closed" and g.gateway._open == {}
        if over == "grpc":
            await ch.close()
        else:
            writer.transport.abort()


# --- the retry budget and backoff, seen from outside ---


async def test_retries_wait_and_successes_earn_them_back(two, mock, monkeypatch):
    monkeypatch.setattr("breakwater.routing.retry.backoff", lambda attempt: 0.3)
    await mock.set("a", fault="500")
    two.gateway._budget.balance = 1.0
    status, _, _, took = await ask(two, mock)
    assert status == 200 and took >= 0.3
    assert (await ask(two, mock))[0] == 502  # nothing left
    await mock.set("a", delay_ms=0)
    for _ in range(9):
        await ask(two, mock)
    await mock.set("a", fault="500")
    assert (await ask(two, mock))[0] == 200


async def test_a_refused_key_is_never_tried_twice(two, mock):
    await mock.set("a", fault="401")
    assert (await ask(two, mock, "only-a"))[0] == 502
    assert (await mock.stats())["counts"]["a.started"] == 1


async def test_streams_teach_the_router_which_provider_is_quick(mock):
    await mock.set("a", delay_ms=300, chunk_ms=0)
    await mock.set("b", delay_ms=10, chunk_ms=0)
    async with run_gateway(config(mock.url) | {"cost_weight": 0.0}) as g:
        for _ in range(8):
            await ask(g, mock, stream=True)
        a, b = (d.health.ttft.value() for d in g.gateway.models["chat"])
        assert a > 0.3 > b > 0.01
        assert (await mock.stats())["counts"]["a.started"] <= 2


async def test_a_broken_stream_is_recorded_as_interrupted(two, mock, monkeypatch):
    rows = []
    monkeypatch.setattr(two.gateway, "_record", rows.append)
    await mock.set("a", fault="drop", fault_after=2, delay_ms=0, chunk_ms=5, chunks=10)
    await ask(two, mock, stream=True)
    assert [(r.status, r.estimated) for r in rows] == [("interrupted", True)]


# --- input limits ---


async def test_body_size_limit(two, mock, monkeypatch):
    monkeypatch.setattr("breakwater.transport.rest.MAX_BODY", 1000)
    assert (await ask(two, mock, user="x" * 2000))[0] == 413
    assert (await ask(two, mock, user="x" * 500))[0] == 200


async def test_numbers_nobody_can_hold_are_the_callers_error(two, mock):
    for field in ("max_tokens", "max_completion_tokens", "seed"):
        assert (await ask(two, mock, **{field: 10**400}))[0] == 400
    async with grpc.aio.insecure_channel(two.grpc) as ch:
        request = pb_request({})
        request.temperature = float("nan")
        with pytest.raises(grpc.aio.AioRpcError) as e:
            await rpc.GatewayServiceStub(ch).CreateChatCompletion(
                pb.CreateChatCompletionRequest(request=request)
            )
        assert e.value.code() is grpc.StatusCode.INVALID_ARGUMENT


# --- the database and shutdown ---


async def test_a_revoked_key_stops_working_when_the_cache_runs_out(database, monkeypatch):
    monkeypatch.setattr(keys, "CACHE_SECONDS", 0.2)
    async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:
        store = keys.KeyStore(pool)
        auth = "Bearer " + await keys.create_key(pool, "acme")
        assert await store.tenant(auth) == "acme"
        await pool.execute("UPDATE api_key SET revoked_at = now()")
        assert await store.tenant(auth) == "acme"
        await asyncio.sleep(0.25)
        with pytest.raises(Exception, match="revoked"):
            await store.tenant(auth)


async def test_rows_wait_while_the_database_is_read_only(database):
    async with asyncpg.create_pool(database, min_size=1, max_size=1) as pool:
        w = UsageWriter(pool)
        for i in range(20):
            w.add(row(i))
        await pool.execute("SET default_transaction_read_only = on")
        async with pool.acquire() as db:  # the pool resets settings when a connection comes back
            await db.execute("SET default_transaction_read_only = on")

            class Same:
                def acquire(self, timeout):
                    return contextlib.nullcontext(db)

            w._pool = Same()
            await w.flush()
            assert len(w._rows) == 20 and w.dropped == 0
            await db.execute("SET default_transaction_read_only = off")
            await w.flush()
            assert w._rows == [] and await db.fetchval("SELECT count(*) FROM usage") == 20


async def test_shutdown_ends_when_the_database_has_gone_silent(mock, database, monkeypatch):
    monkeypatch.setattr("breakwater.app.CLOSE_SECONDS", 0.5)
    monkeypatch.setattr("breakwater.telemetry.usage.CLOSE_SECONDS", 0.5)
    open_, writers = asyncio.Event(), []
    open_.set()

    async def pipe(r, w):
        with contextlib.suppress(Exception):
            while data := await r.read(65536):
                await open_.wait()
                w.write(data)

    async def proxy(r, w):
        r2, w2 = await asyncio.open_connection("127.0.0.1", 55432)
        writers.extend((w, w2))
        await asyncio.gather(pipe(r, w2), pipe(r2, w))

    server = await asyncio.start_server(proxy, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("T_DB", database.replace("55432", str(port)))
    async with run_gateway(config(mock.url) | {"database_url_env": "T_DB"}) as g:
        g.app.worker._usage.add(row(1))
        open_.clear()
        began = time.monotonic()
    assert time.monotonic() - began < 5
    for w in writers:
        w.close()
    server.close()


async def test_grpc_calls_may_finish_during_shutdown(mock):
    await mock.set("a", delay_ms=500, chunk_ms=0)
    async with run_gateway(config(mock.url, only_a=True)) as g:
        ch = grpc.aio.insecure_channel(g.grpc)
        call = rpc.GatewayServiceStub(ch).CreateChatCompletion(
            pb.CreateChatCompletionRequest(request=pb_request({}))
        )
        waiting = asyncio.ensure_future(call)
        await asyncio.sleep(0.2)
    assert (await waiting).completion.id
    await ch.close()
