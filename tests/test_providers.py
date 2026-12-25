"""Adapters against documented wire formats. None of this is a live test of a provider."""

import asyncio
import email.utils
import json
from datetime import UTC, datetime, timedelta

import msgspec
import pytest
from aiohttp import web

from breakwater.core.errors import Kind, UpstreamError
from breakwater.core.model import ChatRequest, features_needed
from breakwater.providers.base import OpenAICompatible, classify, retry_after_seconds, sse_data
from breakwater.providers.gemini import Gemini, to_gemini
from breakwater.providers.groq import Groq
from breakwater.providers.openrouter import OpenRouter
from tests.conftest import chat_body, free_port

TOOLS = [{"type": "function", "function": {"name": "f"}}]
STRICT_TOOLS = [{"type": "function", "function": {"name": "f", "strict": True}}]


def req(**kw) -> ChatRequest:
    return msgspec.convert(chat_body(**kw), ChatRequest)


@pytest.fixture
async def canned():
    """Serves fixed bytes in fixed pieces and remembers what it was sent."""
    seen: list = []
    state = {"pieces": [b"{}"], "status": 200, "headers": {}}

    async def handler(r: web.Request):
        seen.append((r.path_qs, dict(r.headers), await r.json()))
        resp = web.StreamResponse(status=state["status"], headers=state["headers"])
        await resp.prepare(r)
        for p in state["pieces"]:
            await resp.write(p)
        return resp

    app = web.Application()
    app.router.add_post("/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield f"http://127.0.0.1:{port}", state, seen
    await runner.cleanup()


@pytest.mark.parametrize(
    "status,kind",
    [(500, Kind.RETRYABLE), (503, Kind.RETRYABLE), (408, Kind.RETRYABLE), (429, Kind.RATE_LIMITED),
     (400, Kind.CLIENT_ERROR), (422, Kind.CLIENT_ERROR), (401, Kind.FATAL), (402, Kind.FATAL),
     (404, Kind.FATAL)],
)  # fmt: skip
def test_error_classes(status, kind):
    e = classify(status, None, "m", "p")
    assert e.kind is kind
    assert e.status != 401  # our bad key is not the caller's bad key


def test_retry_after_formats():
    assert retry_after_seconds("2.5") == 2.5
    soon = email.utils.format_datetime(datetime.now(UTC) + timedelta(seconds=60))
    assert 57 <= retry_after_seconds(soon) <= 60
    # Hints that would switch a provider off for good are capped or ignored.
    assert retry_after_seconds("Wed, 21 Oct 2099 07:28:00 GMT") == retry_after_seconds("1e12") == 3600
    assert [retry_after_seconds(v) for v in ("inf", "nan", "-inf")] == [None] * 3
    assert retry_after_seconds("-5") == 0
    assert retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    assert retry_after_seconds("soon") is None and retry_after_seconds(None) is None


async def test_sse_survives_any_split():
    raw = 'data: {"a":"é"}\r\n\r\n: comment\n\ndata: [DONE]\n\n'.encode()
    for cut in range(1, len(raw)):

        async def parts(cut=cut):
            yield raw[:cut]
            yield raw[cut:]

        assert [d async for d in sse_data(parts())] == ['{"a":"é"}'.encode(), b"[DONE]"]


async def test_groq_request_and_reply(canned):
    url, state, seen = canned
    state["pieces"] = [json.dumps({
        "id": "chatcmpl-f51b2cd2", "object": "chat.completion", "created": 1730241104,
        "model": "llama-3.3-70b-versatile",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hey"}, "logprobs": None,
                     "finish_reason": "stop"}],
        "usage": {"queue_time": 0.03, "prompt_tokens": 18, "prompt_time": 0.0006, "completion_tokens": 5,
                  "completion_time": 0.4, "total_tokens": 23, "total_time": 0.4},
        "system_fingerprint": "fp_179b0f92c9", "x_groq": {"id": "req_01"}}).encode()]  # fmt: skip
    p = Groq("groq", url, "k")
    r = await p.complete(req(max_tokens=9, presence_penalty=1), "llama-3.3-70b-versatile")
    await p.close()
    assert r.choices[0].message.content == "hey" and r.usage.total_tokens == 23
    path, headers, body = seen[0]
    assert headers["Authorization"] == "Bearer k" and path == "/chat/completions"
    assert body["max_completion_tokens"] == 9 and not {"max_tokens", "presence_penalty"} & body.keys()


async def test_openrouter_comments_and_in_stream_error(canned):
    url, state, _ = canned
    chunk = {"id": "gen-1", "object": "chat.completion.chunk", "created": 1, "model": "m",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi"},
                          "finish_reason": None}]}  # fmt: skip
    err = chunk | {"error": {"code": "server_error", "message": "Provider disconnected"},
                   "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]}  # fmt: skip
    state["pieces"] = [b": OPENROUTER PROCESSING\n\n", b"data: " + json.dumps(chunk).encode() + b"\n\n",
                       b"data: " + json.dumps(err).encode() + b"\n\n"]  # fmt: skip
    p, got = OpenRouter("or", url, "k"), []
    with pytest.raises(UpstreamError, match="or failed mid-stream$") as e:
        async for c in p.stream(req(), "m"):
            got.append(c.choices[0].delta.content)
    await p.close()
    assert got == ["Hi"] and e.value.kind is Kind.RETRYABLE


@pytest.mark.parametrize("cls", [OpenAICompatible, Gemini])
async def test_stream_that_just_stops_is_an_error(canned, cls):
    url, state, _ = canned
    state["pieces"] = [b""]
    p = cls("p", url, "k")
    with pytest.raises(UpstreamError, match="ended the stream early"):
        _ = [c async for c in p.stream(req(), "m")]
    await p.close()


async def test_unreadable_200_is_retryable(canned):
    url, state, _ = canned
    state["pieces"] = [b"<html>proxy page</html>"]
    p = OpenAICompatible("p", url, "k")
    with pytest.raises(UpstreamError) as e:
        await p.complete(req(), "m")
    await p.close()
    assert e.value.kind is Kind.RETRYABLE


def test_gemini_request_translation():
    r = req(
        messages=[
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGk="}}]},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "f", "arguments": '{"x":1}'},
                 "extra_content": {"google": {"thought_signature": "sig"}}},
                {"id": "c2", "type": "function", "function": {"name": "g", "arguments": ""}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
            {"role": "tool", "tool_call_id": "c2", "content": "plain"},
        ],
        max_tokens=5, stop="END", temperature=0,
        tools=[{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}],
        tool_choice="required", response_format={"type": "json_object"},
    )  # fmt: skip
    assert to_gemini(r) == {
        "systemInstruction": {"parts": [{"text": "be brief"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "look"},
                                       {"inlineData": {"mimeType": "image/png", "data": "aGk="}}]},
            {"role": "model", "parts": [
                {"functionCall": {"name": "f", "args": {"x": 1}, "id": "c1"}, "thoughtSignature": "sig"},
                {"functionCall": {"name": "g", "args": {}, "id": "c2"}}]},
            {"role": "user", "parts": [
                {"functionResponse": {"name": "f", "response": {"ok": True}, "id": "c1"}},
                {"functionResponse": {"name": "g", "response": {"result": "plain"}, "id": "c2"}}]},
        ],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 5, "stopSequences": ["END"],
                             "responseMimeType": "application/json"},
        "tools": [{"functionDeclarations": [
            {"name": "f", "description": "", "parametersJsonSchema": {"type": "object"}}]}],
        "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
    }  # fmt: skip


GEMINI_REPLY = {
    "candidates": [{"content": {"role": "model", "parts": [
        {"text": "thinking...", "thought": True}, {"text": "Hel"}, {"text": "lo"},
        {"functionCall": {"name": "f", "args": {"x": 1}}, "thoughtSignature": "c2ln"}]},
        "finishReason": "STOP", "index": 0}],
    "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 3, "thoughtsTokenCount": 10,
                      "totalTokenCount": 17},
    "modelVersion": "gemini-3.8-flash", "responseId": "r1",
}  # fmt: skip


async def test_gemini_unary_reply(canned):
    url, state, seen = canned
    state["pieces"] = [json.dumps(GEMINI_REPLY).encode()]
    p = Gemini("g", url, "k")
    r = await p.complete(req(), "gemini-3.8-flash")
    await p.close()
    m = r.choices[0].message
    assert m.content == "Hello" and r.choices[0].finish_reason == "tool_calls"
    assert m.tool_calls[0].function.arguments == '{"x": 1}' and m.tool_calls[0].id.startswith("call_")
    assert m.tool_calls[0].extra_content.google.thought_signature == "c2ln"
    assert (r.usage.prompt_tokens, r.usage.completion_tokens, r.usage.total_tokens) == (4, 13, 17)
    assert seen[0][0] == "/models/gemini-3.8-flash:generateContent" and seen[0][1]["x-goog-api-key"] == "k"


async def test_gemini_stream_matches_unary(canned):
    url, state, seen = canned
    state["pieces"] = [b"data: " + json.dumps(GEMINI_REPLY).encode() + b"\r\n\r\n"]
    p = Gemini("g", url, "k")
    chunks = [c async for c in p.stream(req(), "gemini-3.8-flash")]
    await p.close()
    deltas = [c.choices[0].delta for c in chunks if c.choices]
    assert "".join(d.content or "" for d in deltas) == "Hello"
    call = next(d.tool_calls[0] for d in deltas if d.tool_calls)
    assert call.extra_content.google.thought_signature == "c2ln" and call.function.name == "f"
    assert chunks[-2].choices[0].finish_reason == "tool_calls" and chunks[-1].usage.total_tokens == 17
    assert seen[0][0].endswith(":streamGenerateContent?alt=sse")


async def test_gemini_blocked_prompt_is_a_client_error(canned):
    url, state, _ = canned
    state["pieces"] = [b'{"promptFeedback":{"blockReason":"SAFETY"}}']
    p = Gemini("g", url, "k")
    with pytest.raises(UpstreamError, match="SAFETY") as e:
        await p.complete(req(), "m")
    await p.close()
    assert e.value.kind is Kind.CLIENT_ERROR


async def test_oversized_replies_are_cut_off(canned, monkeypatch):
    url, state, _ = canned
    monkeypatch.setattr("breakwater.providers.base.MAX_REPLY", 1000)
    monkeypatch.setattr("breakwater.providers.base.MAX_EVENT", 1000)
    p = OpenAICompatible("p", url, "k")
    state["pieces"] = [b"x" * 600] * 3
    with pytest.raises(UpstreamError, match="more than 1000"):
        await p.complete(req(), "m")
    with pytest.raises(UpstreamError, match="more than 1000"):
        [c async for c in p.stream(req(), "m")]
    await p.close()


async def test_comment_lines_do_not_keep_a_stream_waiting_forever():
    async def handler(r):
        resp = web.StreamResponse()
        await resp.prepare(r)
        for _ in range(100):
            await resp.write(b": still working\n\n")
            await asyncio.sleep(0.05)
        return resp

    app = web.Application()
    app.router.add_post("/{tail:.*}", handler)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    p = OpenAICompatible("p", f"http://127.0.0.1:{port}", "k", first_byte_timeout=0.3, idle_timeout=0.2)
    with pytest.raises(UpstreamError) as e:
        async with asyncio.timeout(2):
            [c async for c in p.stream(req(), "m")]
    assert e.value.code == "upstream_timeout"
    await p.close()
    await runner.cleanup()


async def test_our_bad_gemini_key_is_not_the_callers_fault(canned):
    url, state, _ = canned
    state["status"] = 400
    state["pieces"] = [
        b'{"error":{"code":400,"message":"API key not valid.","details":[{"reason":"API_KEY_INVALID"}]}}'
    ]
    p = Gemini("g", url, "k")
    with pytest.raises(UpstreamError) as e:
        await p.complete(req(), "m")
    assert e.value.kind is Kind.FATAL
    await p.close()


def test_provider_account_details_do_not_reach_callers():
    assert "org_123" not in classify(429, None, "limit for organization org_123", "p").message


@pytest.mark.parametrize(
    ("adapter", "fields", "feature"),
    [(Groq, {"presence_penalty": 1}, "penalties"), (Groq, {"frequency_penalty": -1}, "penalties"),
     (Gemini, {"tools": TOOLS, "parallel_tool_calls": False}, "single_tool_call"),
     (Gemini, {"tools": STRICT_TOOLS}, "strict_tools")],
)  # fmt: skip
def test_fields_a_provider_lacks_send_the_request_elsewhere(adapter, fields, feature):
    needs = features_needed(req(**fields))
    assert feature in needs and feature not in adapter.supports and needs <= OpenAICompatible.supports
