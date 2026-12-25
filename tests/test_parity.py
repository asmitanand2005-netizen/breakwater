"""One suite, two transports. REST and gRPC must give the same answer and send the same thing upstream."""

import json

import aiohttp
import grpc
import pytest

from breakwater.v1 import gateway_pb2 as pb
from breakwater.v1 import gateway_pb2_grpc as rpc
from tests.conftest import chat_body, deployment, provider, run_gateway

SCHEMA = {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1}}}
TOOL = {"type": "function", "function": {"name": "get_weather", "description": "d", "parameters": SCHEMA}}
IMAGE = "data:image/png;base64,aGk="

# name -> (REST body, the same request in protobuf)
CASES = {
    "plain": (chat_body(), {}),
    "sampling": (
        chat_body(temperature=0.5, top_p=0.9, max_tokens=7, seed=3, stop=["x", "y"], user="u",
                  presence_penalty=0.1, frequency_penalty=0.2),
        dict(temperature=0.5, top_p=0.9, max_tokens=7, seed=3, stop=["x", "y"], user="u",
             presence_penalty=0.1, frequency_penalty=0.2),
    ),
    "zero is not unset": (chat_body(temperature=0, seed=0), dict(temperature=0, seed=0)),
    "usage": (chat_body(stream_options={"include_usage": True}), dict(include_usage=True)),
    "tools": (
        chat_body(tools=[TOOL], tool_choice="auto", parallel_tool_calls=False),
        dict(tools=[pb.Tool(name="get_weather", description="d", parameters_json=json.dumps(SCHEMA))],
             tool_choice="auto", parallel_tool_calls=False),
    ),
    "forced tool": (
        chat_body(tools=[TOOL], tool_choice={"type": "function", "function": {"name": "get_weather"}}),
        dict(tools=[pb.Tool(name="get_weather", description="d", parameters_json=json.dumps(SCHEMA))],
             tool_choice_function="get_weather"),
    ),
    "json schema": (
        chat_body(response_format={"type": "json_schema",
                                   "json_schema": {"name": "s", "schema": SCHEMA, "strict": True}}),
        dict(response_format=pb.ResponseFormat(type="json_schema", schema_name="s", strict=True,
                                               schema_json=json.dumps(SCHEMA))),
    ),
    "conversation with image and tool result": (
        chat_body(messages=[
            {"role": "system", "content": "s"},
            {"role": "user", "content": [{"type": "text", "text": "what"},
                                         {"type": "image_url", "image_url": {"url": IMAGE}}]},
            {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function":
                                                  {"name": "get_weather", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ]),
        dict(messages=[
            pb.Message(role="system", text="s"),
            pb.Message(role="user", parts=pb.ContentParts(parts=[
                pb.ContentPart(text="what"), pb.ContentPart(image_url=pb.ImageUrl(url=IMAGE))])),
            pb.Message(role="assistant",
                       tool_calls=[pb.ToolCall(id="c1", name="get_weather", arguments="{}")]),
            pb.Message(role="tool", tool_call_id="c1", text="ok"),
        ]),
    ),
    "unknown model": (chat_body("nope"), dict(model="nope")),
    "no messages": (chat_body(messages=[]), dict(messages=[])),
    "bad role": (chat_body(messages=[{"role": "robot", "content": "x"}]),
                 dict(messages=[pb.Message(role="robot", text="x")])),
    "bad tool choice": (chat_body(tool_choice="maybe"), dict(tool_choice="maybe")),
}  # fmt: skip

SCENARIOS = {
    "ok": {},
    "tool call": {"tool_call": True},
    "upstream 500": {"fault": "500"},
    "upstream 400": {"fault": "400"},
    "upstream 429": {"fault": "429", "retry_after": "30"},
    "drops mid-stream": {"fault": "drop", "fault_after": 2},
}

GRPC_TO_HTTP = {"INVALID_ARGUMENT": 400, "NOT_FOUND": 404, "RESOURCE_EXHAUSTED": 429, "UNAVAILABLE": 502}


def pb_request(fields: dict) -> pb.ChatRequest:
    base = {"model": "chat", "messages": [pb.Message(role="user", text="hi there")]}
    return pb.ChatRequest(**base | fields)


def norm_usage(u):
    return u and (u["prompt_tokens"], u["completion_tokens"], u["total_tokens"])


def norm_call(t):
    f = t.get("function", {})
    return t.get("index"), t.get("id"), f.get("name"), f.get("arguments")


async def rest(url, body, stream):
    """(status, code, message, normalised choices, usage)"""
    async with aiohttp.ClientSession() as s, s.post(f"{url}/v1/chat/completions", json=body) as r:
        raw = await r.read()
        if r.status != 200:
            e = json.loads(raw)["error"]
            return r.status, e["code"], e["message"], [], None
        if not stream:
            d = json.loads(raw)
            m = d["choices"][0]
            calls = [norm_call(t) for t in m["message"].get("tool_calls") or []]
            out = [(m["index"], None, m["message"]["content"], calls, m["finish_reason"])]
            return 200, None, None, out, norm_usage(d["usage"])
        out, usage, error = [], None, (200, None, None)
        for line in raw.decode().splitlines():
            if not line.startswith("data: ") or line.endswith("[DONE]"):
                continue
            d = json.loads(line[6:])
            if "error" in d:
                error = (502, d["error"]["code"], d["error"]["message"])
                continue
            usage = norm_usage(d.get("usage")) or usage
            for c in d["choices"]:
                delta = c["delta"]
                calls = [norm_call(t) for t in delta.get("tool_calls") or []]
                out.append((c["index"], delta.get("role"), delta.get("content"), calls, c["finish_reason"]))
        return *error, out, usage


def get(m, f):
    return getattr(m, f) if m.HasField(f) else None


async def over_grpc(target, req, stream):
    async with grpc.aio.insecure_channel(target) as ch:
        stub = rpc.GatewayServiceStub(ch)
        out, usage = [], None
        u = lambda x: (x.prompt_tokens, x.completion_tokens, x.total_tokens)  # noqa: E731
        try:
            if not stream:
                c = (await stub.CreateChatCompletion(pb.CreateChatCompletionRequest(request=req))).completion
                for x in c.choices:
                    calls = [(None, t.id, t.name, t.arguments) for t in x.tool_calls]
                    out.append((x.index, None, get(x, "content"), calls, get(x, "finish_reason")))
                return 200, None, None, out, u(c.usage)
            async for r in stub.StreamChatCompletion(pb.StreamChatCompletionRequest(request=req)):
                if r.chunk.HasField("usage"):
                    usage = u(r.chunk.usage)
                for x in r.chunk.choices:
                    calls = [
                        (t.index, get(t, "id"), get(t, "name"), get(t, "arguments")) for t in x.tool_calls
                    ]
                    row = x.index, get(x, "role"), get(x, "content"), calls, get(x, "finish_reason")
                    out.append(row)
            return 200, None, None, out, usage
        except grpc.aio.AioRpcError as e:
            code = dict(e.trailing_metadata())["breakwater-error-code"]
            return GRPC_TO_HTTP[e.code().name], code, e.details(), out, usage


async def both(mock, body, fields, stream, **scenario):
    """Each transport gets its own fresh gateway, so breakers and limits start equal."""
    answers, upstream = [], []
    for transport in ("rest", "grpc"):
        await mock.http.post(f"{mock.url}/_mock/reset")
        await mock.set("a", **{"delay_ms": 0, "chunk_ms": 0, "chunks": 4, **scenario})
        cfg = {"providers": {"a": provider(mock.url, "a")}, "models": {"chat": [deployment("a")]}}
        async with run_gateway(cfg) as g:
            if transport == "rest":
                answers.append(await rest(g.url, body | {"stream": stream}, stream))
            else:
                answers.append(await over_grpc(g.grpc, pb_request(fields), stream))
        upstream.append([r["body"] for r in (await mock.stats())["recent"]])
    return answers, upstream


@pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])
@pytest.mark.parametrize("case", CASES)
async def test_requests(mock, case, stream):
    (a, b), (up_a, up_b) = await both(mock, *CASES[case], stream)
    assert a == b
    assert up_a == up_b
    bad = case in ("unknown model", "no messages", "bad role", "bad tool choice")
    assert (a[0] != 200) == bad and len(up_a) == (0 if bad else 1)


@pytest.mark.parametrize("stream", [False, True], ids=["unary", "stream"])
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_upstream_behaviour(mock, scenario, stream):
    (a, b), (up_a, up_b) = await both(mock, *CASES["usage"], stream, **SCENARIOS[scenario])
    assert a == b
    assert len(up_a) == len(up_b) >= 1


async def test_model_list(two, mock):
    async with mock.http.get(f"{two.url}/v1/models") as r:
        ids = [m["id"] for m in (await r.json())["data"]]
    async with grpc.aio.insecure_channel(two.grpc) as ch:
        got = await rpc.GatewayServiceStub(ch).ListModels(pb.ListModelsRequest())
    assert ids == [m.id for m in got.models] == ["chat", "only-a"]


async def test_grpc_cancel_closes_upstream(two, mock):
    from tests.test_gateway_rest import closed_within

    await mock.set("a", delay_ms=0, chunk_ms=100, chunks=500)
    async with grpc.aio.insecure_channel(two.grpc) as ch:
        call = rpc.GatewayServiceStub(ch).StreamChatCompletion(
            pb.StreamChatCompletionRequest(request=pb_request({}))
        )
        await call.read()
        call.cancel()
        assert await closed_within(mock, 1) < 1


async def test_deeply_nested_json_inside_grpc_is_the_callers_error(two):
    deep = '{"x":' * 50_000 + "0" + "}" * 50_000
    async with grpc.aio.insecure_channel(two.grpc) as channel:
        request = pb.ChatRequest(model="chat", messages=[pb.Message(role="user", text="hi")],
                                 tools=[pb.Tool(name="f", parameters_json=deep)])  # fmt: skip
        with pytest.raises(grpc.aio.AioRpcError) as e:
            await rpc.GatewayServiceStub(channel).CreateChatCompletion(
                pb.CreateChatCompletionRequest(request=request)
            )
    assert e.value.code() is grpc.StatusCode.INVALID_ARGUMENT
