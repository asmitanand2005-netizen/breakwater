"""Many requests at once, slow answers, slow readers: where one party can get in another's way."""

import asyncio
import contextlib
import json
import socket
import time

import asyncpg
import grpc
import msgspec
import pytest
from aiohttp import web
from opentelemetry import trace

from breakwater.authz import keys
from breakwater.config import Config, build_models
from breakwater.core.model import ChatRequest
from breakwater.core.pipeline import Call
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


ANSWER = {"id": "x", "object": "chat.completion", "created": 1, "model": "m",
          "choices": [{"index": 0, "message": {"role": "assistant", "content": "ten chars."},
                       "finish_reason": "stop"}]}  # fmt: skip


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


async def error_in_stream(r):
    resp = web.StreamResponse()
    await resp.prepare(r)
    await resp.write(
        b'data: {"id":"x","object":"chat.completion.chunk","created":1,"model":"m","choices":[]}\n\n'
    )
    await resp.write(b'data: {"error":{"message":"org-SECRET"}}\n\n')
    return resp


async def test_provider_text_in_a_stream_is_not_passed_on(mock):
    async with upstream(error_in_stream) as url, run_gateway(config(url, only_a=True)) as g:
        _, body, *_ = await ask(g, mock, stream=True)
        assert b"failed mid-stream" in body and b"SECRET" not in body


def big_event(size):
    chunk = {
        "id": "x",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "m",
        "choices": [{"index": 0, "delta": {"content": "z" * size}, "finish_reason": "stop"}],
    }
    return b"data: " + json.dumps(chunk).encode() + b"\n\n"


async def endless(r):
    resp = web.StreamResponse()
    await resp.prepare(r)
    while True:
        await resp.write(big_event(50_000))


async def one_big_event(r):
    resp = web.StreamResponse()
    await resp.prepare(r)
    await resp.write(big_event(3_900_000) + b"data: [DONE]\n\n")
    return resp


async def test_no_write_waits_forever(monkeypatch):
    """The last piece of a stream and unary replies as well, not only the chunks in between."""
    from breakwater.transport import rest

    monkeypatch.setattr(rest, "WRITE_SECONDS", 0.1)

    async def stuck(message):
        if message["type"] == "http.response.body":
            await asyncio.sleep(3600)

    async with asyncio.timeout(2):
        for more in (True, False):
            with pytest.raises(rest.ClientGone):
                await rest._write(stuck, b"x", more)
        with pytest.raises(rest.ClientGone):
            await rest.reply(stuck, 200, b"x", [])


@pytest.mark.parametrize(
    ("over", "provider_sends"), [("rest", endless), ("grpc", endless), ("rest", one_big_event)]
)
async def test_an_unread_stream_is_dropped(over, provider_sends, monkeypatch):
    monkeypatch.setattr(f"breakwater.transport.{over}.WRITE_SECONDS", 0.5)
    async with upstream(provider_sends) as url, run_gateway(config(url, only_a=True)) as g:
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
            sock = socket.socket()  # with a small buffer, or the kernel takes in megabytes by itself
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.setblocking(False)
            await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
            _, writer = await asyncio.open_connection(sock=sock, limit=1024)
            writer.write(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n")
            writer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        await asyncio.wait_for(ended.wait(), 10)
        assert g.gateway._open == {}
        if over == "grpc":
            await ch.close()
        else:
            writer.transport.abort()


# --- recovery, and what must not count against a provider ---


def half_open(gateway, probes_out=2):
    """The provider was off for 30 s and one probe place is left."""
    breaker = gateway.models["only-a"][0].health.breaker
    for _ in range(10):
        breaker.acquire().fail()
    breaker._opened_at -= 31
    for _ in range(probes_out):
        breaker.acquire()
    return breaker


async def test_long_streams_do_not_hold_up_the_recovery(two, mock):
    await mock.set("a", delay_ms=0, chunk_ms=100, chunks=300)
    breaker = half_open(two.gateway, probes_out=0)
    body = chat_body("only-a", stream=True)
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(3):
            r = await stack.enter_async_context(mock.http.post(f"{two.url}/v1/chat/completions", json=body))
            await r.content.readline()
        assert breaker.state.value == "half_open"  # nothing has ended yet
        await mock.set("a", delay_ms=0)
        assert (await ask(two, mock))[0] == 200  # there is another provider, so that one takes it
        assert (await mock.stats())["counts"]["b.ok"] == 1
        assert [(await ask(two, mock, "only-a"))[0] for _ in range(5)] == [200] * 5
        assert breaker.state.value == "closed"


@pytest.mark.parametrize("ending", ["client error", "cancelled"])
async def test_every_ending_frees_the_probe(two, mock, ending):
    breaker = half_open(two.gateway)
    if ending == "client error":
        await mock.set("a", fault="400")
        assert (await ask(two, mock, "only-a"))[0] == 400
    else:
        await mock.set("a", fault="hang")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ask(two, mock, "only-a"), 0.3)
        await asyncio.sleep(0.1)
    assert breaker.available()


async def test_a_closed_stream_frees_its_place_in_the_window(two, mock):
    await mock.set("a", delay_ms=0, chunk_ms=50, chunks=300)
    breaker = two.gateway.models["only-a"][0].health.breaker
    permits = []
    acquire = breaker.acquire
    breaker.acquire = lambda: permits.append(acquire()) or permits[-1]
    async with mock.http.post(f"{two.url}/v1/chat/completions", json=chat_body("only-a", stream=True)) as r:
        await r.content.readline()
    await asyncio.sleep(0.3)
    assert permits[0]._done and not breaker._window


async def test_flagged_prompts_do_not_switch_a_provider_off(mock):
    async def moderated(r):
        if (await r.json())["messages"][0]["content"] == "bad":
            return web.json_response({"error": {"message": "flagged for org-SECRET"}}, status=403)
        return web.json_response(ANSWER)

    async with upstream(moderated) as url, run_gateway(config(url, only_a=True)) as g:
        bad = {"model": "chat", "messages": [{"role": "user", "content": "bad"}]}
        for _ in range(12):
            async with mock.http.post(f"{g.url}/v1/chat/completions", json=bad) as r:
                assert r.status == 502 and "SECRET" not in await r.text()
        assert (await ask(g, mock))[0] == 200


async def by_name(authorization):
    return authorization or "ann"


async def test_a_refused_key_is_noticed_even_if_every_tenant_asks_once(mock):
    async def refused(r):
        return web.json_response({"error": {"message": "no"}}, status=403)

    await mock.set("b", delay_ms=0)
    async with upstream(refused) as url:
        cfg = config(url)
        cfg["providers"]["b"] = provider(mock.url, "b")
        async with run_gateway(cfg) as g:
            g.app.worker.rest._authenticate = by_name

            async def one(i):
                async with mock.http.post(
                    f"{g.url}/v1/chat/completions", json=chat_body(), headers={"Authorization": f"t{i}"}
                ) as r:
                    return r.status

            assert await asyncio.gather(*(one(i) for i in range(100))) == [200] * 100
            assert g.gateway._budget.balance > 24  # a refusal costs no retry
            assert g.gateway.models["chat"][0].health.breaker.state.value == "open"


async def test_streams_that_die_late_do_not_win_a_provider_back(two, mock):
    await mock.set("a", fault="drop", fault_after=5, delay_ms=0, chunk_ms=100, chunks=50)
    breaker = half_open(two.gateway, probes_out=0)
    got = await asyncio.gather(*(ask(two, mock, stream=True) for _ in range(40)))
    assert sum(b"[DONE]" not in body for _, body, *_ in got) == 3  # only the probes
    assert breaker.state.value == "open"


async def test_broken_streams_and_connections_count_against_a_provider(two, mock):
    window = two.gateway.models["only-a"][0].health.breaker._window
    await mock.set("a", fault="drop", fault_after=2, delay_ms=0, chunk_ms=0)
    await ask(two, mock, "only-a", stream=True)
    assert list(window) == [False]
    await ask(two, mock, "only-a")
    assert window.count(False) == 4  # three tries, connection cut each time


@pytest.mark.parametrize("fault", ["429", "403", "slow"])
async def test_refusals_free_the_probe_and_send_the_tenant_elsewhere(mock, fault):
    calls = []

    async def handler(r):
        calls.append(1)
        if fault == "slow":
            await asyncio.sleep(3)
        return web.json_response({"error": {"message": "no"}}, status=429 if fault == "429" else 403)

    await mock.set("b", delay_ms=0)
    async with upstream(handler) as url:
        cfg = config(url, answer_timeout=0.3)
        cfg["providers"]["b"] = provider(mock.url, "b")
        cfg["models"]["only-a"] = cfg["models"]["chat"][:1]
        async with run_gateway(cfg) as g:
            rows = []
            g.gateway._record = rows.append
            breaker = half_open(g.gateway)
            assert (await ask(g, mock))[0] == 200 and breaker.available()
            assert [(await ask(g, mock))[0] for _ in range(4)] == [200] * 4 and len(calls) == 1
            if fault == "slow":
                await ask(g, mock, "only-a")
                assert (rows[-1].status, rows[-1].tokens_in, rows[-1].estimated) == (
                    "upstream_timeout",
                    3,
                    True,
                )


async def test_a_tenant_that_left_a_stalled_stream_goes_elsewhere(two, mock):
    await mock.set("a", fault="hang_mid", fault_after=2, delay_ms=0, chunk_ms=0)
    await mock.set("b", delay_ms=0, chunk_ms=0)

    async def impatient(after=0.0):
        await asyncio.sleep(after)
        with contextlib.suppress(TimeoutError):
            return (await asyncio.wait_for(ask(two, mock, stream=True), 1.3))[0]

    assert await impatient() is None
    await asyncio.sleep(0.1)
    assert [await impatient() for _ in range(5)] == [200] * 5
    [key] = two.gateway._avoid
    two.gateway._avoid[key] = 0  # after the pause one request looks again, and its first chunk proves nothing
    got = await asyncio.gather(*(impatient(i / 10) for i in range(6)))
    assert got.count(None) == 1
    assert 25 < two.gateway._avoid[key] - time.monotonic() <= 30
    await mock.set("a", delay_ms=0, chunk_ms=300, chunks=6)  # slow but moving: stopping it says nothing
    two.gateway._avoid.clear()
    assert await impatient() is None
    await asyncio.sleep(0.1)
    assert not two.gateway._avoid


async def test_a_caller_that_stops_reading_does_not_blame_the_provider(two, mock):
    await mock.set("a", delay_ms=0, chunk_ms=0)
    req = msgspec.json.decode(json.dumps(chat_body(stream=True)), type=ChatRequest)
    stream = await two.gateway.stream(req, Call("r", "ann", trace.INVALID_SPAN))
    await anext(stream)
    await anext(stream)
    await asyncio.sleep(1.1)
    await stream.close()
    assert not two.gateway._avoid


async def test_a_pause_ends_although_other_providers_serve_the_tenant(two, mock):
    for p in "ab":
        await mock.set(p, delay_ms=0)
    b = two.gateway.models["chat"][1]
    two.gateway._avoid["anonymous", b.name] = 1.0  # long over
    assert (await ask(two, mock))[0] == 200  # a takes it
    assert two.gateway._avoided("anonymous", [b]) == set()


@pytest.mark.parametrize("fault", ["500", "429"])
async def test_an_avoided_provider_is_better_than_one_that_just_failed(two, mock, fault):
    await mock.set("a", fault=fault, retry_after="1")
    await mock.set("b", delay_ms=0)
    two.gateway._avoid_for("anonymous", two.gateway.models["chat"][1])
    status, _, _, took = await ask(two, mock)
    assert status == 200 and took < 0.8
    counts = (await mock.stats())["counts"]
    assert (counts["a.started"], counts["b.started"]) == (1, 1)


async def test_with_everything_avoided_a_provider_is_still_used(two, mock):
    await mock.set("a", delay_ms=0)
    two.gateway._avoid_for("anonymous", two.gateway.models["only-a"][0])
    assert (await ask(two, mock, "only-a"))[0] == 200


async def test_a_stream_proves_recovery_when_it_has_ended(two, mock):
    await mock.set("a", delay_ms=0, chunk_ms=0)
    breaker = half_open(two.gateway, probes_out=0)
    for i in range(3):
        assert breaker.state.value == "half_open", i
        await ask(two, mock, "only-a", stream=True)
    assert breaker.state.value == "closed"


async def test_a_stream_that_ended_ends_the_pause(two, mock):
    await mock.set("a", delay_ms=0, chunk_ms=0)
    dep = two.gateway.models["only-a"][0]
    two.gateway._avoid_for("anonymous", dep)
    dep.health.rate_limited(time.monotonic() - 60, 0)
    await ask(two, mock, "only-a", stream=True)
    assert not two.gateway._avoid and dep.health._strikes == 0


async def test_a_wrong_key_counts_at_once(two, mock):
    await mock.set("a", fault="401")
    await ask(two, mock)
    assert list(two.gateway.models["only-a"][0].health.breaker._window) == [False]


async def test_after_the_pause_one_request_finds_out_for_the_tenant(two, mock):
    gw = two.gateway
    dep = gw.models["chat"][0]
    await mock.set("a", delay_ms=300)
    gw._avoid["anonymous", dep.name] = time.monotonic() - 1
    await asyncio.gather(*(ask(two, mock) for _ in range(6)))
    counts = (await mock.stats())["counts"]
    assert (counts["a.started"], counts["b.started"]) == (1, 5)
    assert gw._avoid == {}  # it answered, so everybody may go back
    await ask(two, mock)
    assert (await mock.stats())["counts"]["a.started"] == 2


async def test_leaving_during_a_pause_between_tries_costs_nothing(two, mock, monkeypatch):
    rows = []
    monkeypatch.setattr(two.gateway, "_record", rows.append)
    await mock.set("a", fault="429", retry_after="1.5")
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(ask(two, mock, "only-a"), 0.4)
    await asyncio.sleep(0.1)
    assert (rows[0].status, rows[0].tokens_in, rows[0].estimated) == ("client_closed", 0, False)


async def test_a_long_answer_arrives_whole(mock):
    text = "é" * 300_000

    async def long(r):
        answer = json.loads(json.dumps(ANSWER))
        answer["choices"][0]["message"]["content"] = text
        return web.json_response(answer)

    async with upstream(long) as url, run_gateway(config(url, only_a=True)) as g:
        _, body, headers, _ = await ask(g, mock)
        assert json.loads(body)["choices"][0]["message"]["content"] == text
        assert int(headers["Content-Length"]) == len(body)


async def test_retry_after_on_a_503_and_no_redirects(mock):
    seen = []

    async def handler(r):
        seen.append(r.path)
        if "moved" in r.path:
            return web.json_response(ANSWER)
        if len(seen) == 1:
            return web.Response(status=307, headers={"Location": "/moved"})
        return web.Response(status=503, headers={"Retry-After": "20"})

    async with upstream(handler) as url, run_gateway(config(url, only_a=True)) as g:
        assert (await ask(g, mock))[0] == 502 and len(seen) == 1  # our key must not follow a redirect
        assert (await ask(g, mock))[0] >= 500
        status, _, headers, _ = await ask(g, mock)
        assert status == 503 and int(headers["Retry-After"]) >= 19 and len(seen) == 2


async def test_overhead_is_in_milliseconds_and_missing_counts_are_estimates(mock, monkeypatch):
    async def slow(r):
        await asyncio.sleep(1.5 if "long" in str(await r.json()) else 0.1)
        return web.json_response(ANSWER)

    async with upstream(slow) as url, run_gateway(config(url, only_a=True)) as g:
        rows = []
        monkeypatch.setattr(g.gateway, "_record", rows.append)
        began = time.perf_counter()
        await ask(g, mock)
        took = (time.perf_counter() - began) * 1000
        assert 0.01 < rows[0].overhead_ms < took - 95
        assert rows[0].estimated and (rows[0].tokens_in, rows[0].tokens_out) == (3, 3)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(ask(g, mock, user="long"), 0.3)
        await asyncio.sleep(0.1)
        fn = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "x" * 400}}
        ANSWER["choices"][0]["message"]["tool_calls"] = [fn]
        try:
            await ask(g, mock)
        finally:
            del ANSWER["choices"][0]["message"]["tool_calls"]
        assert rows[2].tokens_out == 103
        assert (rows[1].status, rows[1].estimated, rows[1].tokens_in) == ("client_closed", True, 3)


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


async def test_going_back_to_a_provider_that_refused_is_a_retry(two, mock):
    await mock.set("a", fault="429", retry_after="0")
    two.gateway._budget.balance = 0.0
    assert (await ask(two, mock, "only-a"))[0] == 429
    assert (await mock.stats())["counts"]["a.started"] == 1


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
