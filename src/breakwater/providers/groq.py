"""Groq: OpenAI format, minus a few fields. https://console.groq.com/docs/api-reference"""

import msgspec

from breakwater.core.model import ChatRequest
from breakwater.providers.base import OpenAICompatible


class Groq(OpenAICompatible):
    otel_name = "groq"

    def adapt(self, req: ChatRequest) -> ChatRequest:
        # Groq deprecated max_tokens, and does not support the penalties on any model.
        return msgspec.structs.replace(
            req, max_tokens=None, max_completion_tokens=req.output_limit,
            presence_penalty=None, frequency_penalty=None,
        )  # fmt: skip
