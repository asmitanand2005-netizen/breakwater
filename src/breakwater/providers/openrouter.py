"""OpenRouter: OpenAI format. https://openrouter.ai/docs/api/reference/streaming

Its two streaming quirks are handled in the base adapter: ": OPENROUTER PROCESSING" comment lines
are skipped, and a chunk with a top-level "error" after a 200 is a failure.
"""

from breakwater.providers.base import OpenAICompatible


class OpenRouter(OpenAICompatible):
    otel_name = "openrouter"
