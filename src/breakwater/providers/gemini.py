"""Google Gemini through its native API: a full translation, not the OpenAI-compatible endpoint.

https://ai.google.dev/api/generate-content
"""

import json
import secrets
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import msgspec

from breakwater.core.errors import Kind, UpstreamError
from breakwater.core.model import (
    AssistantMessage,
    ChatChunk,
    ChatCompletion,
    ChatRequest,
    Choice,
    ChunkChoice,
    Delta,
    ExtraContent,
    FunctionCall,
    FunctionDelta,
    GoogleExtra,
    ImagePart,
    Message,
    NamedToolChoice,
    ToolCall,
    ToolCallDelta,
    Usage,
    text_of,
)  # fmt: skip
from breakwater.providers.base import HTTPProvider


class _In(msgspec.Struct, rename="camel", omit_defaults=True):
    pass


class _Call(_In):
    name: str
    args: dict[str, Any] = {}
    id: str | None = None


class _Part(_In):
    text: str | None = None
    thought: bool = False
    function_call: _Call | None = None
    thought_signature: str | None = None


class _Content(_In):
    parts: list[_Part] = []


class _Candidate(_In):
    content: _Content = msgspec.field(default_factory=_Content)
    finish_reason: str | None = None


class _UsageMeta(_In):
    prompt_token_count: int = 0
    candidates_token_count: int = 0
    thoughts_token_count: int = 0
    total_token_count: int = 0


class _Feedback(_In):
    block_reason: str | None = None


class _Reply(_In):
    candidates: list[_Candidate] = []
    usage_metadata: _UsageMeta | None = None
    prompt_feedback: _Feedback | None = None
    response_id: str | None = None


FINISH = {"STOP": "stop", "MAX_TOKENS": "length", "MALFORMED_FUNCTION_CALL": "stop", "OTHER": "stop"}
_reply = msgspec.json.Decoder(_Reply)


def finish_reason(raw: str | None, has_calls: bool) -> str | None:
    if raw is None:
        return None
    if has_calls and raw == "STOP":  # Gemini has no separate reason for tool calls
        return "tool_calls"
    return FINISH.get(raw, "content_filter")  # SAFETY, RECITATION, BLOCKLIST, ...


def usage_of(reply: _Reply) -> Usage | None:
    if not (u := reply.usage_metadata):
        return None
    out = u.candidates_token_count + u.thoughts_token_count  # thinking is billed as output
    return Usage(
        prompt_tokens=u.prompt_token_count, completion_tokens=out, total_tokens=u.prompt_token_count + out
    )


def _parts(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return [{"text": content or ""}]
    parts: list[dict[str, Any]] = []
    for p in content:
        if isinstance(p, ImagePart):
            head, _, data = p.image_url.url.partition(",")
            mime = head.removeprefix("data:").removesuffix(";base64")
            parts.append({"inlineData": {"mimeType": mime, "data": data}})
        else:
            parts.append({"text": p.text})
    return parts


def _json_object(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        value = text
    return value if isinstance(value, dict) else {"result": value}


def _contents(messages: list[Message]) -> list[dict[str, Any]]:
    """Gemini wants the function's name with its result; OpenAI only sends the call's id."""
    names: dict[str, str] = {}
    out: list[dict[str, Any]] = []

    def add(role: str, parts: list[dict[str, Any]]) -> None:
        # Several tool results in a row belong to one turn.
        if out and out[-1]["role"] == role:
            out[-1]["parts"] += parts
        else:
            out.append({"role": role, "parts": parts})

    for m in messages:
        if m.role == "user":
            add("user", _parts(m.content))
        elif m.role == "assistant":
            parts = _parts(m.content) if m.content else []
            for c in m.tool_calls or []:
                names[c.id] = c.function.name
                call = {"name": c.function.name, "args": _json_object(c.function.arguments), "id": c.id}
                part: dict[str, Any] = {"functionCall": call}
                if c.extra_content and c.extra_content.google and c.extra_content.google.thought_signature:
                    part["thoughtSignature"] = c.extra_content.google.thought_signature
                parts.append(part)
            add("model", parts or [{"text": ""}])
        elif m.role == "tool":
            if m.tool_call_id not in names:
                raise UpstreamError(
                    Kind.CLIENT_ERROR, f"tool message answers unknown tool_call_id {m.tool_call_id!r}",
                    status=400, code="invalid_request_error",
                )  # fmt: skip
            response = _json_object(text_of(m.content))
            result = {"name": names[m.tool_call_id], "response": response, "id": m.tool_call_id}
            add("user", [{"functionResponse": result}])
    return out


def to_gemini(req: ChatRequest) -> dict[str, Any]:
    body: dict[str, Any] = {"contents": _contents(req.messages)}
    system = [text_of(m.content) for m in req.messages if m.role in ("system", "developer")]
    if system:
        body["systemInstruction"] = {"parts": [{"text": t} for t in system]}
    config: dict[str, Any] = {
        "temperature": req.temperature, "topP": req.top_p, "maxOutputTokens": req.output_limit,
        "stopSequences": [req.stop] if isinstance(req.stop, str) else req.stop, "seed": req.seed,
        "presencePenalty": req.presence_penalty, "frequencyPenalty": req.frequency_penalty,
    }  # fmt: skip
    if req.response_format and req.response_format.type != "text":
        config["responseMimeType"] = "application/json"
        if req.response_format.json_schema:
            config["responseJsonSchema"] = req.response_format.json_schema.schema
    if config := {k: v for k, v in config.items() if v is not None}:
        body["generationConfig"] = config
    if req.tools:
        declarations = []
        for t in req.tools:
            f = {"name": t.function.name, "description": t.function.description or ""}
            schema = {"parametersJsonSchema": t.function.parameters} if t.function.parameters else {}
            declarations.append(f | schema)
        body["tools"] = [{"functionDeclarations": declarations}]
    if req.tool_choice is not None:
        if isinstance(req.tool_choice, NamedToolChoice):
            calling = {"mode": "ANY", "allowedFunctionNames": [req.tool_choice.function.name]}
        else:
            calling = {"mode": {"none": "NONE", "auto": "AUTO", "required": "ANY"}[req.tool_choice]}
        body["toolConfig"] = {"functionCallingConfig": calling}
    return body


def _extra(part: _Part) -> ExtraContent | None:
    return ExtraContent(google=GoogleExtra(thought_signature=s)) if (s := part.thought_signature) else None


class Gemini(HTTPProvider):
    otel_name = "gcp.gemini"
    supports = frozenset(
        {"tools", "vision", "json_object", "json_schema", "penalties"}
    )  # no remote image URLs

    def _headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self._api_key}

    def _decode(self, raw: bytes) -> _Reply:
        try:
            reply = _reply.decode(raw)
        except msgspec.DecodeError as e:
            raise UpstreamError(Kind.RETRYABLE, f"{self.name} sent an unreadable reply") from e
        if reply.prompt_feedback and (why := reply.prompt_feedback.block_reason):
            raise UpstreamError(
                Kind.CLIENT_ERROR,
                f"{self.name} blocked the prompt ({why})",
                status=400,
                code="content_filter",
            )
        return reply

    async def complete(self, req: ChatRequest, model: str) -> ChatCompletion:
        body = msgspec.json.encode(to_gemini(req))
        reply = self._decode(await self._post(f"{self.base_url}/models/{model}:generateContent", body))
        if not reply.candidates:
            raise UpstreamError(Kind.RETRYABLE, f"{self.name} sent no candidates")
        cand = reply.candidates[0]
        texts = [p.text for p in cand.content.parts if p.text is not None and not p.thought]
        calls = [
            ToolCall(
                id=p.function_call.id or f"call_{secrets.token_hex(8)}", type="function",
                function=FunctionCall(name=p.function_call.name, arguments=json.dumps(p.function_call.args)),
                extra_content=_extra(p),
            )
            for p in cand.content.parts if p.function_call
        ]  # fmt: skip
        message = AssistantMessage(content="".join(texts) if texts else None)
        if calls:
            message.tool_calls = calls
        return ChatCompletion(
            id=reply.response_id or f"chatcmpl-{secrets.token_hex(12)}", created=int(time.time()),
            model=model,
            choices=[Choice(message=message, finish_reason=finish_reason(cand.finish_reason, bool(calls)))],
            usage=usage_of(reply),
        )  # fmt: skip

    async def stream(self, req: ChatRequest, model: str) -> AsyncGenerator[ChatChunk]:
        body = msgspec.json.encode(to_gemini(req))
        url = f"{self.base_url}/models/{model}:streamGenerateContent?alt=sse"
        rid, created = f"chatcmpl-{secrets.token_hex(12)}", int(time.time())
        calls = 0
        finished = False
        usage: Usage | None = None

        def chunk(delta: Delta, finish: str | None = None) -> ChatChunk:
            choice = ChunkChoice(delta=delta, finish_reason=finish)
            return ChatChunk(id=rid, created=created, model=model, choices=[choice])

        first = True
        async with aclosing(self._events(url, body)) as events:
            async for data in events:
                reply = self._decode(data)
                usage = usage_of(reply) or usage  # cumulative: the last one is the total
                if first:
                    first = False
                    yield chunk(Delta(role="assistant", content=""))
                for cand in reply.candidates[:1]:
                    for p in cand.content.parts:
                        if p.function_call:
                            fn = FunctionDelta(
                                name=p.function_call.name, arguments=json.dumps(p.function_call.args)
                            )
                            call = ToolCallDelta(
                                index=calls, id=p.function_call.id or f"call_{secrets.token_hex(8)}",
                                type="function", function=fn,
                            )  # fmt: skip
                            if extra := _extra(p):
                                call.extra_content = extra
                            calls += 1
                            yield chunk(Delta(tool_calls=[call]))
                        elif p.text and not p.thought:
                            yield chunk(Delta(content=p.text))
                    if reason := finish_reason(cand.finish_reason, calls > 0):
                        finished = True
                        yield chunk(Delta(), reason)
        if not finished:
            raise UpstreamError(Kind.RETRYABLE, f"{self.name} ended the stream early")
        if usage:
            yield ChatChunk(id=rid, created=created, model=model, choices=[], usage=usage)
