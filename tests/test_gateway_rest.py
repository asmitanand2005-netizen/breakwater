"""REST behaviour end to end: real sockets, real gateway, mock provider."""

import asyncio
import contextlib
import json
import time

import aiohttp
import openai
import pytest

from tests.conftest import chat_body, deployment, provider, run_gateway

TEXT = "the quick brown fox jumps "


@pytest.fixture
async def client(two):
    async with openai.AsyncOpenAI(base_url=f"{two.url}/v1", api_key="any", max_retries=0) as c:
        yield c


async def test_openai_client_unary(client):
    r = await client.chat.completions.create(**chat_body())
    assert r.choices[0].message.content == TEXT and r.choices[0].finish_reason == "stop"
    assert r.model == "chat" and r.usage.completion_tokens == 5


async def test_openai_client_stream(client):
    s = await client.chat.completions.create(**chat_body(stream=True, stream_options={"include_usage": True}))
    chunks = [c async for c in s]
    assert "".join(c.choices[0].delta.content or "" for c in chunks if c.choices) == TEXT
    assert chunks[-1].usage.completion_tokens == 5 and chunks[0].model == "chat"


async def test_stream_hides_usage_nobody_asked_for(client):
    s = await client.chat.completions.create(**chat_body(stream=True))
    chunks = [c async for c in s]
    assert all(c.choices for c in chunks) and all("usage" not in c.model_fields_set for c in chunks)


async def test_openai_client_stream_helper_with_tools(client, mock):
    await mock.set("a", delay_ms=0, chunk_ms=0, tool_call=True)
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
    async with client.chat.completions.stream(**chat_body(tools=tools)) as s:
        final = await s.get_final_completion()
    call = final.choices[0].message.tool_calls[0]
    assert (call.function.name, json.loads(call.function.arguments)) == ("get_weather", {"city": "Pune"})
    assert final.choices[0].finish_reason == "tool_calls"


async def test_openai_client_models_and_errors(client):
    assert [m.id async for m in await client.models.list()] == ["chat", "only-a"]
    with pytest.raises(openai.NotFoundError, match="does not exist"):
        await client.chat.completions.create(**chat_body("nope"))


@pytest.mark.parametrize(
    "body,expect",
    [
        (b"{", "not valid JSON"),
        (b'{"model":"chat"}', "messages"),
        (json.dumps(chat_body(messages=[])).encode(), "must not be empty"),
        (json.dumps(chat_body(logit_bias={"1": 2})).encode(), "logit_bias"),
        (json.dumps(chat_body(temperature="hot")).encode(), "temperature"),
    ],
)
async def test_bad_requests_get_400_and_never_reach_a_provider(two, mock, body, expect):
    async with mock.http.post(f"{two.url}/v1/chat/completions", data=body) as r:
        assert r.status == 400 and expect in (await r.json())["error"]["message"]
    assert (await mock.stats())["counts"] == {}


async def test_unknown_path_and_method(two, mock):
    assert (await mock.http.get(f"{two.url}/nope")).status == 404
    assert (await mock.http.get(f"{two.url}/v1/chat/completions")).status == 405


async def ask(two, mock, model="chat", **kw):
    t = time.perf_counter()
    async with mock.http.post(f"{two.url}/v1/chat/completions", json=chat_body(model, **kw)) as r:
        return r.status, await r.read(), dict(r.headers), time.perf_counter() - t


async def test_all_500s_from_one_provider_still_99_percent_success(two, mock):
    await mock.set("a", fault="500")
    gate = asyncio.Semaphore(10)

    async def one(i):
        async with gate:
            return (await ask(two, mock, stream=i % 5 == 0))[0]

    codes = await asyncio.gather(*(one(i) for i in range(1000)))
    counts = (await mock.stats())["counts"]
    assert codes.count(200) >= 990
    assert 10 <= counts["a.500"] <= 25  # the breaker cut it off
    assert counts["a.500"] + counts["b.ok"] <= 1000 + 25


@pytest.mark.parametrize(
    ("fault", "stream"),  # a dropped stream has started already: see the mid-stream tests
    [
        ("429", True),
        ("429", False),
        ("hang", True),
        ("hang", False),
        ("401", True),
        ("401", False),
        ("drop", False),
    ],
)
async def test_failover_before_first_byte(mock, fault, stream):
    await mock.set("a", fault=fault, delay_ms=0, fault_after=0)
    await mock.set("b", delay_ms=0, chunk_ms=0)
    cfg = {
        "providers": {
            "a": provider(mock.url, "a", first_byte_timeout=0.3, answer_timeout=0.3),
            "b": provider(mock.url, "b"),
        },
        "models": {"chat": [deployment("a", 1), deployment("b", 2)]},
        "cost_weight": 1.0,
    }
    async with run_gateway(cfg) as g:
        status, _, _, took = await ask(g, mock, stream=stream)
        assert status == 200 and took < 1
        counts = (await mock.stats())["counts"]
        assert counts["a.started"] == 1 and counts["b.ok"] == 1


async def test_client_error_is_not_retried(two, mock):
    await mock.set("a", fault="400")
    status, body, *_ = await ask(two, mock)
    assert status == 400 and b"Invalid request" in body
    assert (await mock.stats())["counts"] == {"a.started": 1, "a.400": 1}


async def test_retry_after_is_honoured_then_the_limited_provider_is_skipped(two, mock):
    await mock.set("a", fault="429", retry_after="30")
    assert (await ask(two, mock))[0] == 200
    await asyncio.sleep(1.1)  # a refusal without the header would be forgotten by now
    assert (await ask(two, mock))[0] == 200
    counts = (await mock.stats())["counts"]
    assert counts["a.429"] == 1 and counts["b.ok"] == 2


async def test_sole_provider_rate_limited_waits_or_reports(two, mock):
    await mock.set("a", fault="429", retry_after="1")
    status, _, headers, took = await ask(two, mock, "only-a")
    assert status == 429 and 2 <= took < 2.8  # waited 1 s before each of two retries, not after the last
    await asyncio.sleep(1)
    await mock.set("a", fault="429", retry_after="30")
    status, _, headers, took = await ask(two, mock, "only-a")
    assert status == 429 and headers["Retry-After"] == "30" and took < 0.5


async def test_total_outage_does_not_multiply_load(two, mock):
    for p in "ab":
        await mock.set(p, fault="500")
    codes = [(await ask(two, mock))[0] for _ in range(300)]
    counts = (await mock.stats())["counts"]
    assert set(codes) <= {502, 503}
    assert counts["a.started"] + counts["b.started"] <= 40


async def test_no_retry_once_the_budget_is_spent(two, mock):
    await mock.set("a", fault="500")
    two.gateway._budget.balance = 1.5
    assert [(await ask(two, mock))[0] for _ in range(3)] == [200, 502, 502]
    assert (await mock.stats())["counts"]["b.started"] == 1


async def test_mid_stream_failure_is_reported_not_hidden_or_retried(two, mock):
    await mock.set("a", fault="drop", fault_after=3, delay_ms=0, chunk_ms=5, chunks=10)
    status, body, *_ = await ask(two, mock, stream=True)
    events = [line[6:] for line in body.decode().splitlines() if line.startswith("data: ")]
    assert status == 200 and events[-1] != "[DONE]"
    assert json.loads(events[-1])["error"]["code"] == "upstream_error"
    assert sum('"content":"' in e and '"content":""' not in e for e in events) == 3
    assert "b.started" not in (await mock.stats())["counts"]


async def test_openai_client_raises_on_mid_stream_failure(client, mock):
    await mock.set("a", fault="drop", fault_after=3, delay_ms=0, chunk_ms=5)
    got = []
    with pytest.raises(openai.APIError):
        async for c in await client.chat.completions.create(**chat_body(stream=True)):
            got.append(c)
    assert len(got) == 4


async def test_silence_mid_stream_times_out(mock):
    await mock.set("a", fault="hang_mid", delay_ms=0, chunk_ms=0)
    cfg = {
        "providers": {"a": provider(mock.url, "a", idle_timeout=0.3)},
        "models": {"chat": [deployment("a")]},
    }
    async with run_gateway(cfg) as g:
        status, body, _, took = await ask(g, mock, stream=True)
        assert status == 200 and b"upstream_timeout" in body and took < 1


async def closed_within(mock, seconds):
    """Seconds until the mock saw its client go away."""
    t = time.perf_counter()
    while time.perf_counter() - t < seconds:
        if (await mock.stats())["counts"].get("a.client_closed"):
            return time.perf_counter() - t
        await asyncio.sleep(0.01)
    raise AssertionError(f"upstream still open after {seconds} s")


@pytest.mark.parametrize("stream", [True, False])
async def test_client_cancel_closes_upstream_within_a_second(two, mock, stream):
    await mock.set("a", delay_ms=0 if stream else 5000, chunk_ms=100, chunks=500)
    async with aiohttp.ClientSession() as s:
        task = asyncio.create_task(s.post(f"{two.url}/v1/chat/completions", json=chat_body(stream=stream)))
        if stream:
            r = await task
            await r.content.readany()
            r.close()
        else:
            await asyncio.sleep(0.2)
            task.cancel()
    assert await closed_within(mock, 1) < 1
    assert two.gateway.models["chat"][0].health.breaker._window.count(False) == 0


async def test_stream_is_not_buffered(two, mock):
    await mock.set("a", delay_ms=0, chunk_ms=100, chunks=6)
    t, arrivals = time.perf_counter(), []
    async with mock.http.post(f"{two.url}/v1/chat/completions", json=chat_body(stream=True)) as r:
        async for _ in r.content.iter_any():
            arrivals.append(time.perf_counter() - t)
    assert arrivals[0] < 0.1 and arrivals[-1] > 0.45 and len(arrivals) >= 6


@pytest.mark.parametrize("value", ["inf", "nan", "1e308"])
async def test_nonsense_retry_after(two, mock, value):
    await mock.set("a", fault="429", retry_after=value)
    status, body, headers, _ = await ask(two, mock, "only-a")
    assert status == 429 and json.loads(body)["error"]["code"] == "rate_limit_exceeded"
    assert two.gateway.models["only-a"][0].health.usable_in(time.monotonic()) <= 3600


async def test_deeply_nested_body_is_a_400(two, mock):
    # Free-form JSON, so the decoder follows it all the way down instead of stopping at a type error.
    body = json.dumps(
        chat_body(tools=[{"type": "function", "function": {"name": "f", "parameters": {"x": 0}}}])
    )
    body = body.replace('{"x": 0}', '{"x":' * 50_000 + "0" + "}" * 50_000)
    async with mock.http.post(f"{two.url}/v1/chat/completions", data=body) as r:
        assert r.status == 400 and "error" in await r.json()


async def test_a_bug_still_gets_a_json_answer(two, mock, monkeypatch):
    rows = []
    monkeypatch.setattr(two.gateway, "_record", rows.append)
    monkeypatch.setattr("breakwater.core.pipeline.choose", lambda *a: 1 / 0)
    for stream in (False, True):
        status, body, headers, _ = await ask(two, mock, stream=stream)
        assert status == 500 and json.loads(body)["error"]["code"] == "internal_error"
        assert b"division" not in body and headers["X-Request-ID"]
    assert [r.status for r in rows] == ["internal_error"] * 2


@pytest.mark.parametrize("weight", [0.5, 1.0])
@pytest.mark.parametrize("stream", [True, False])
async def test_a_tenant_that_gave_up_on_a_hanging_provider_goes_elsewhere(mock, weight, stream):
    await mock.set("a", fault="hang")
    await mock.set("b", delay_ms=0, chunk_ms=0)
    cfg = {
        "providers": {"a": provider(mock.url, "a"), "b": provider(mock.url, "b")},
        "models": {"chat": [deployment("a", 1), deployment("b", 9)], "only-a": [deployment("a", 1)]},
        "cost_weight": weight,
    }

    async def tenant(authorization):
        return authorization or "ann"

    async with run_gateway(cfg) as g:
        g.app.worker.rest._authenticate = tenant

        async def gives_up(model="chat", **headers):
            url = f"{g.url}/v1/chat/completions"
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(1.2):
                    async with mock.http.post(
                        url, json=chat_body(model, stream=stream), headers=headers
                    ) as r:
                        return r.status

        assert await gives_up() is None
        await asyncio.sleep(0.1)
        assert [await gives_up() for _ in range(5)] == [200] * 5
        # Nobody else is affected: not through the breaker, not through the latency score.
        health = g.gateway.models["chat"][0].health
        assert health.breaker._window.count(False) == 0 and health.ttft.value() is None
        assert g.gateway._avoided("bob", g.gateway.models["chat"]) == set()
        # With nowhere else to go the provider is still tried.
        started = (await mock.stats())["counts"]["a.started"]
        await gives_up("only-a")
        assert (await mock.stats())["counts"]["a.started"] == started + 1


async def test_a_short_retry_after_is_really_waited_out(two, mock):
    await mock.set("a", fault="429", retry_after="0.2")
    for _ in range(6):
        await ask(two, mock, "only-a")
        await asyncio.sleep(0.25)
    assert (await mock.stats())["counts"]["a.429"] == 18  # three attempts each, none cut short
