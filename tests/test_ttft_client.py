"""The measuring tool itself has to be right: check it against known mock delays."""

import argparse

from bench.ttft_client import run


async def go(mock_url, model):
    return await run(
        argparse.Namespace(
            base_url=mock_url, api_key="k", model=model, rate=20, warmup=0.5, duration=1, out=""
        )
    )


async def test_reports_known_delay(mock_url):
    d = await go(mock_url, "mock")
    assert d["offered"] == 20 and all(s["ok"] and s["chunks"] == 37 for s in d["samples"])
    ttfts = sorted(s["ttft"] for s in d["samples"])
    assert 0.2 <= ttfts[0] and ttfts[10] < 0.25


async def test_failures_and_dropped_streams_are_not_ok(mock_url):
    for m in ("mock-500", "mock-drop"):
        assert not any(s["ok"] for s in (await go(mock_url, m))["samples"])
