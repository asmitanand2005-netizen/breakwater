"""The request and response model shared by every transport and provider.

Field names follow the OpenAI chat contract. Unknown request fields are refused rather than
silently dropped, so a caller never believes an option took effect when it did not.
"""

from typing import Annotated, Any, Literal

import msgspec


class Struct(msgspec.Struct, omit_defaults=True):
    pass


class RequestStruct(Struct, forbid_unknown_fields=True):
    pass


class GoogleExtra(Struct):
    thought_signature: str | None = None


class ExtraContent(Struct):
    """Gemini wants its thought signature back with each tool call; Google's OpenAI format puts it here."""

    google: GoogleExtra | None = None


class FunctionCall(Struct):
    name: str
    arguments: str


class ToolCall(Struct):
    id: str
    type: Literal["function"]  # no default: omit_defaults would then drop it from replies
    function: FunctionCall
    extra_content: ExtraContent | None = None


class ImageUrl(RequestStruct):
    url: str
    detail: str | None = None


class TextPart(RequestStruct, tag="text", tag_field="type"):
    text: str


class ImagePart(RequestStruct, tag="image_url", tag_field="type"):
    image_url: ImageUrl


class Message(Struct):
    """Not strict: clients echo assistant messages back with provider extras such as "annotations"."""

    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[TextPart | ImagePart] | None = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None


class FunctionDef(RequestStruct):
    name: str
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class Tool(RequestStruct):
    type: Literal["function"]
    function: FunctionDef


class NamedFunction(RequestStruct):
    name: str


class NamedToolChoice(RequestStruct):
    type: Literal["function"]
    function: NamedFunction


class JsonSchema(RequestStruct):
    name: str
    description: str | None = None
    schema: dict[str, Any] | None = None
    strict: bool | None = None


class ResponseFormat(RequestStruct):
    type: Literal["text", "json_object", "json_schema"]
    json_schema: JsonSchema | None = None


class StreamOptions(RequestStruct):
    include_usage: bool = False


Integer = Annotated[int, msgspec.Meta(ge=-(2**63), le=2**63 - 1)]  # what gRPC and the providers can hold


class ChatRequest(RequestStruct):
    model: str
    messages: list[Message]
    stream: bool | None = None
    stream_options: StreamOptions | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: Integer | None = None
    max_completion_tokens: Integer | None = None
    stop: str | list[str] | None = None
    seed: Integer | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    tools: list[Tool] | None = None
    tool_choice: Literal["none", "auto", "required"] | NamedToolChoice | None = None
    parallel_tool_calls: bool | None = None
    response_format: ResponseFormat | None = None
    user: str | None = None

    @property
    def output_limit(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @property
    def wants_usage(self) -> bool:
        return bool(self.stream_options and self.stream_options.include_usage)


class Usage(Struct, omit_defaults=False, kw_only=True):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class AssistantMessage(Struct, omit_defaults=False, kw_only=True):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ToolCall] | msgspec.UnsetType | None = msgspec.UNSET


class Choice(Struct, omit_defaults=False, kw_only=True):
    index: int = 0
    message: AssistantMessage
    finish_reason: str | None = None


class ChatCompletion(Struct, omit_defaults=False, kw_only=True):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage | None = None


class FunctionDelta(Struct):
    name: str | None = None
    arguments: str | None = None


class ToolCallDelta(Struct, omit_defaults=False, kw_only=True):
    index: int = 0
    id: str | msgspec.UnsetType | None = msgspec.UNSET
    type: str | msgspec.UnsetType | None = msgspec.UNSET
    function: FunctionDelta | msgspec.UnsetType = msgspec.UNSET
    extra_content: ExtraContent | msgspec.UnsetType | None = msgspec.UNSET


class Delta(Struct):
    role: str | None = None
    content: str | None = None
    tool_calls: list[ToolCallDelta] | None = None


class ChunkChoice(Struct, omit_defaults=False, kw_only=True):
    index: int = 0
    delta: Delta
    finish_reason: str | None = None


class ChatChunk(Struct, omit_defaults=False, kw_only=True):
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int
    model: str
    choices: list[ChunkChoice]
    usage: Usage | msgspec.UnsetType | None = msgspec.UNSET


def features_needed(req: ChatRequest) -> frozenset[str]:
    need = set()
    if req.tools:
        need.add("tools")
        if req.parallel_tool_calls is False:
            need.add("single_tool_call")
        if any(t.function.strict for t in req.tools):
            need.add("strict_tools")
    if req.presence_penalty or req.frequency_penalty:
        need.add("penalties")
    if req.response_format and req.response_format.type != "text":
        need.add(req.response_format.type)
    for m in req.messages:
        if isinstance(m.content, list):
            for part in m.content:
                if isinstance(part, ImagePart):
                    need.add("vision")
                    if not part.image_url.url.startswith("data:"):
                        need.add("remote_image")
    return frozenset(need)


def text_of(content: str | list[TextPart | ImagePart] | None) -> str:
    if isinstance(content, list):
        return "".join(p.text for p in content if isinstance(p, TextPart))
    return content or ""


def estimate_input_tokens(req: ChatRequest) -> int:
    """Rough on purpose (4 characters a token): ranks providers, and stands in for missing usage."""
    return sum(len(text_of(m.content)) for m in req.messages) // 4 + 1
