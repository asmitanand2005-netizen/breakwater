"""What can be benchmarked, and how to start each one."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Exec = Callable[[str, list[str]], str]


@dataclass
class Target:
    url: str
    services: list[str] = field(default_factory=list)
    model: str = "mock"
    env: dict[str, str] = field(default_factory=dict)
    settle_s: float = 2
    prepare: Callable[[Exec], str] = lambda _: "sk-none"  # returns the API key to use
    after: Callable[[Exec], dict[str, Any]] = lambda _: {}  # evidence collected once the load stops


ALL: dict[str, Target] = {"direct": Target("http://mock:9000")}
