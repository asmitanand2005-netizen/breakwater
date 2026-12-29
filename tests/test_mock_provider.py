import asyncio
import json
import time

import aiohttp
import pytest


@pytest.fixture
async def http():
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        yield s


def body(model="mock", **kw):
    return {"model": model, "messages": [{"role": "user", "content": "hi there"}], **kw}


async def post(http, url, b, provider="a"):
    return await http.post(f"{url}/p/{provider}/v1/chat/completions", json=b)


async def test_unary_shape_and_delay(mock_url, http):
    t = time.perf_counter()
    r = await post(http, mock_url, body())
    d = await r.json()
    assert 0.2 <= time.perf_counter() - t < 0.35
    assert d["choices"][0]["message"]["content"].startswith("the quick brown fox")
    assert d["usage"] == {"prompt_tokens": 2, "completion_tokens": 37, "total_tokens": 39}


async def test_stream_timing_and_usage(mock_url, http):
    t = time.perf_counter()
    r = await post(http, mock_url, body(stream=True, stream_options={"include_usage": True}))
    first, texts, last = None, [], None
    async for line in r.content:
        if not line.startswith(b"data: "):
            continue
        last = line[6:].strip()
        if last == b"[DONE]":
            continue
        d = json.loads(last)
        if d["choices"] and d["choices"][0]["delta"].get("content"):
            first = first or time.perf_counter() - t
            texts.append(d["choices"][0]["delta"]["content"])
        usage = d.get("usage")
    assert 0.2 <= first < 0.35
    assert time.perf_counter() - t >= 0.2 + 36 * 0.015
    assert len(texts) == 37 and last == b"[DONE]" and usage["completion_tokens"] == 37


@pytest.mark.parametrize("code", [400, 401, 429, 500])
async def test_error_faults(mock_url, http, code):
    r = await post(http, mock_url, body(f"mock-{code}"))
    assert r.status == code
    assert (await r.json())["error"]["message"]
    assert r.headers.get("Retry-After") == ("1" if code == 429 else None)


async def test_an_error_can_take_its_time(mock_url, http):
    await http.post(
        f"{mock_url}/_mock/scenario", json={"provider": "a", "fault": "500", "error_delay_ms": 300}
    )
    t = time.perf_counter()
    assert (await post(http, mock_url, body())).status == 500
    assert time.perf_counter() - t >= 0.3


async def test_hang(mock_url, http):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(post(http, mock_url, body("mock-hang")), 0.5)


@pytest.mark.parametrize("fault,exc", [("mock-drop", aiohttp.ClientError), ("mock-hang_mid", TimeoutError)])
async def test_mid_stream_faults(mock_url, http, fault, exc):
    r = await post(http, mock_url, body(fault, stream=True))
    got = b""

    async def read():
        nonlocal got
        async for part in r.content.iter_any():
            got += part

    with pytest.raises(exc):
        await asyncio.wait_for(read(), 1)
    assert got.count(b'"content":"') == 1 + 5 and b"[DONE]" not in got


async def test_scenario_is_per_provider_and_disconnect_is_seen(mock_url, http):
    await http.post(f"{mock_url}/_mock/scenario", json={"provider": "a", "fault": "500"})
    assert (await post(http, mock_url, body(), "a")).status == 500
    r = await post(http, mock_url, body(stream=True), "b")
    assert r.status == 200
    await r.content.readany()
    r.close()
    await asyncio.sleep(0.2)
    counts = (await (await http.get(f"{mock_url}/_mock/stats")).json())["counts"]
    assert counts["a.500"] == 1 and counts["b.client_closed"] == 1


async def test_fault_rate(mock_url, http):
    await http.post(
        f"{mock_url}/_mock/scenario", json={"provider": "a", "fault": "500", "fault_rate": 0.3, "delay_ms": 0}
    )
    codes = [(await post(http, mock_url, body())).status for _ in range(400)]
    assert 70 < codes.count(500) < 170


async def test_unary_drop_and_hang_mid_and_bad_fault(mock_url, http):
    with pytest.raises(aiohttp.ClientError):
        await post(http, mock_url, body("mock-drop"))
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(post(http, mock_url, body("mock-hang_mid")), 0.5)
    r = await http.post(f"{mock_url}/_mock/scenario", json={"provider": "a", "fault": "typo"})
    assert r.status == 400
    await asyncio.sleep(0.1)
    counts = (await (await http.get(f"{mock_url}/_mock/stats")).json())["counts"]
    assert counts["a.drop"] == 1 and counts["a.client_closed"] == 1  # only the hang was closed by us
