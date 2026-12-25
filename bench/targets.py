"""What can be benchmarked, and how to start each one."""

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Exec = Callable[[str, list[str]], str]  # run a command inside a service's container


@dataclass
class Target:
    url: str
    services: list[str] = field(default_factory=list)
    model: str = "mock"
    env: dict[str, str] = field(default_factory=dict)
    settle_s: float = 2
    prepare: Callable[[Exec], str] = lambda _: "sk-none"  # returns the API key to use
    after: Callable[[Exec], dict[str, Any]] = lambda _: {}  # evidence collected once the load stops


def psql(run: Exec, query: str) -> str:
    return run("postgres", ["psql", "-U", "bench", "-d", "bench", "-Atc", query])


def settled_count(run: Exec, query: str, limit_s: int = 100) -> int:
    """Usage rows are written in batches; wait until the count stops moving."""
    last, same = -1, 0
    for _ in range(limit_s // 5):
        now = int(psql(run, query))
        same = same + 1 if now == last and now > 0 else 0
        if same == 3:
            break
        last = now
        time.sleep(5)
    return last


def traces_exported(run: Exec, service: str) -> dict[str, int]:
    return json.loads(run("mock", ["python", "-m", "bench.count_traces", service]))


def litellm(service: str, admin: str = "", admin_port: int = 4000) -> Target:
    def prepare(run: Exec) -> str:
        """One stored virtual key, as in LiteLLM's own benchmark; the master key only creates it."""
        code = (
            "import json,urllib.request as u;"
            f"r=u.Request('http://127.0.0.1:{admin_port}/key/generate',b'{{}}',"
            "{'Authorization':'Bearer sk-bench-master','Content-Type':'application/json'});"
            "print(json.load(u.urlopen(r))['key'])"
        )
        return run(admin or service, ["python", "-c", code]).splitlines()[-1]

    def after(run: Exec) -> dict[str, Any]:
        return {
            "usage_rows": settled_count(run, 'select count(*) from "LiteLLM_SpendLogs"'),
            "traces": traces_exported(run, "litellm"),
        }

    return Target(f"http://{service}:4000", [service], prepare=prepare, after=after, settle_s=10)


def breakwater_key(run: Exec) -> str:
    cli = ["python", "-m", "breakwater.cli", "create-key", "--tenant", "bench"]
    return run("breakwater", cli).splitlines()[-1]


def breakwater_evidence(run: Exec) -> dict[str, Any]:
    return {
        "usage_rows": settled_count(run, "select count(*) from usage"),
        "traces": traces_exported(run, "breakwater"),
        "overhead_ms_p50_p99": psql(
            run,
            "select percentile_cont(array[0.5, 0.99]) within group (order by overhead_ms) from usage",
        ),
    }


ALL: dict[str, Target] = {
    "breakwater": Target(
        "http://breakwater:8000",
        ["breakwater"],
        prepare=breakwater_key,
        after=breakwater_evidence,
        settle_s=10,
    ),
    "breakwater-bare": Target("http://breakwater-bare:8000", ["breakwater-bare"], settle_s=10),
    "direct": Target("http://mock:9000"),
    "litellm": litellm("litellm"),
    "litellm-granian": litellm("litellm-granian"),
    "litellm-gateway": litellm("litellm-gateway", "litellm-backend", 4001),
    "litellm-bare": Target(
        "http://litellm-bare:4000", ["litellm-bare"], prepare=lambda _: "sk-bench-master", settle_s=10
    ),
}
