"""Protobuf messages to and from the core model. Nothing here decides anything."""

import math
from typing import Any

import msgspec
from msgspec import UNSET

from breakwater.core import model as m
from breakwater.core.errors import bad_request
from breakwater.v1 import gateway_pb2 as pb


def opt(message: Any, field: str) -> Any:
    return getattr(message, field) if message.HasField(field) else None


def _object(text: str | None, what: str) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        return msgspec.json.decode(text, type=dict[str, Any])
    except msgspec.DecodeError as e:
        raise bad_request(f"{what} must be a JSON object: {e}") from e
    except RecursionError as e:
        raise bad_request(f"{what} is nested too deeply") from e


def _message(p: pb.Message) -> m.Message:
    content: Any = None
    which = p.WhichOneof("content")
    if which == "text":
        content = p.text
    elif which == "parts":
        content = [
            m.TextPart(text=part.text)
            if part.WhichOneof("part") == "text"
            else m.ImagePart(
                image_url=m.ImageUrl(url=part.image_url.url, detail=opt(part.image_url, "detail"))
            )
            for part in p.parts.parts
        ]
    calls = [
        m.ToolCall(
            id=c.id, type="function", function=m.FunctionCall(name=c.name, arguments=c.arguments),
            extra_content=m.ExtraContent(google=m.GoogleExtra(thought_signature=c.thought_signature))
            if c.HasField("thought_signature") else None,
        )
        for c in p.tool_calls
    ]  # fmt: skip
    return m.Message(
        role=p.role,  # type: ignore[arg-type]  # checked in request()
        content=content, name=opt(p, "name"), tool_calls=calls or None,
        tool_call_id=opt(p, "tool_call_id"),
    )  # fmt: skip


def _response_format(p: pb.ResponseFormat) -> m.ResponseFormat:
    schema = None
    if p.HasField("schema_name"):
        schema = m.JsonSchema(
            name=p.schema_name, description=opt(p, "schema_description"),
            schema=_object(opt(p, "schema_json"), "schema_json"), strict=opt(p, "strict"),
        )  # fmt: skip
    return m.ResponseFormat(type=p.type, json_schema=schema)  # type: ignore[arg-type]


def request(p: pb.ChatRequest, stream: bool) -> m.ChatRequest:
    choice: Any = opt(p, "tool_choice")
    if p.HasField("tool_choice_function"):
        choice = m.NamedToolChoice(type="function", function=m.NamedFunction(name=p.tool_choice_function))
    req = m.ChatRequest(
        model=p.model, messages=[_message(x) for x in p.messages], stream=stream,
        stream_options=m.StreamOptions(include_usage=True) if p.include_usage else None,
        temperature=opt(p, "temperature"), top_p=opt(p, "top_p"), max_tokens=opt(p, "max_tokens"),
        max_completion_tokens=opt(p, "max_completion_tokens"), stop=list(p.stop) or None,
        seed=opt(p, "seed"), presence_penalty=opt(p, "presence_penalty"),
        frequency_penalty=opt(p, "frequency_penalty"),
        tools=[
            m.Tool(type="function", function=m.FunctionDef(
                name=t.name, description=opt(t, "description"),
                parameters=_object(opt(t, "parameters_json"), "parameters_json"), strict=opt(t, "strict"),
            )) for t in p.tools
        ] or None,
        tool_choice=choice, parallel_tool_calls=opt(p, "parallel_tool_calls"),
        response_format=_response_format(p.response_format) if p.HasField("response_format") else None,
        user=opt(p, "user"),
    )  # fmt: skip
    for name in ("temperature", "top_p", "presence_penalty", "frequency_penalty"):
        if not math.isfinite(getattr(req, name) or 0):  # JSON has no such numbers, so REST cannot send them
            raise bad_request(f"{name} must be a finite number")
    try:  # structs do not check types when built directly; hold gRPC to the same rules as REST
        return msgspec.convert(msgspec.to_builtins(req), m.ChatRequest)
    except msgspec.ValidationError as e:
        raise bad_request(str(e)) from e


def _signature(extra: Any) -> str | None:
    return extra.google.thought_signature if extra and extra.google else None


def _usage(u: Any) -> pb.Usage | None:
    if not u:
        return None
    return pb.Usage(
        prompt_tokens=u.prompt_tokens, completion_tokens=u.completion_tokens, total_tokens=u.total_tokens
    )


def completion(c: m.ChatCompletion) -> pb.ChatCompletion:
    choices = [
        pb.Choice(
            index=x.index, content=x.message.content, finish_reason=x.finish_reason,
            tool_calls=[
                pb.ToolCall(id=t.id, name=t.function.name, arguments=t.function.arguments,
                            thought_signature=_signature(t.extra_content))
                for t in x.message.tool_calls or []
            ],
        )
        for x in c.choices
    ]  # fmt: skip
    return pb.ChatCompletion(
        id=c.id, created=c.created, model=c.model, choices=choices, usage=_usage(c.usage)
    )


def _call_delta(t: m.ToolCallDelta) -> pb.ToolCallDelta:
    fn = t.function or m.FunctionDelta()
    return pb.ToolCallDelta(
        index=t.index, id=t.id or None, name=fn.name, arguments=fn.arguments,
        thought_signature=_signature(t.extra_content),
    )  # fmt: skip


def chunk(c: m.ChatChunk) -> pb.ChatChunk:
    choices = [
        pb.ChunkChoice(
            index=x.index, role=x.delta.role, content=x.delta.content, finish_reason=x.finish_reason,
            tool_calls=[_call_delta(t) for t in x.delta.tool_calls or []],
        )
        for x in c.choices
    ]  # fmt: skip
    usage = _usage(c.usage) if c.usage is not UNSET else None
    return pb.ChatChunk(id=c.id, created=c.created, model=c.model, choices=choices, usage=usage)
