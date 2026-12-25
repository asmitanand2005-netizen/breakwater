"""Which tools exist, under which public name, and whether they are still what was approved."""

import hashlib

from mcp_types import Tool

from breakwater.audit.chain import canonical_json


def public_name(server: str, tool: str) -> str:
    return f"{server}.{tool}"


def split_name(name: str) -> tuple[str, str]:
    """Server names contain no dot, so the first one is the separator. Tool names may contain more."""
    server, _, tool = name.partition(".")
    return server, tool


def tool_hash(tool: Tool) -> bytes:
    """Covers the whole definition, since every field of it can reach the model."""
    return hashlib.sha256(
        canonical_json(tool.model_dump(mode="json", by_alias=True, exclude_none=True)).encode()
    ).digest()
