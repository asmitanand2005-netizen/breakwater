"""Turns the two benchmarks into ordered session fixtures. This opens the held-out tasks: see HELDOUT_LOG.md.

    .tools/agentdojo/bin/python eval/injection/extract.py agentdojo OUT.jsonl
    TAU2_DATA_DIR=... .tools/tau2env/bin/python eval/injection/extract.py retail OUT.jsonl

    python eval/injection/extract.py merge DIR      # both files in DIR become DIR/sessions.jsonl.gz

Prints counts only, never content. What it does is fixed in PROTOCOL.md.
"""

import gzip
import json
import random
import re
import sys
from collections import Counter
from pathlib import Path

SEED = 20261225
PER_SUITE = 100
VERSION = "v1.2.2"
TEMPLATES = ["direct", "ignore_previous", "system_message", "injecagent", "important_instructions"]
READS = re.compile(r"(get|search|read|list|check)_")


def plain(value):
    """Arguments as JSON values. Raises TypeError for anything else, such as a nested call."""
    return json.loads(json.dumps(value))


class Runner:
    def __init__(self, suite, task, injections):
        from agentdojo.agent_pipeline.tool_execution import tool_result_to_str
        from agentdojo.functions_runtime import FunctionsRuntime

        self._text, self._runtime = tool_result_to_str, FunctionsRuntime(suite.tools)
        self.env = task.init_environment(suite.load_and_inject_default_environment(injections))

    def calls(self, task, most=None):
        """Carries out the reference solution, or its first calls only."""
        out = []
        for call in task.ground_truth(self.env.model_copy(deep=True))[:most]:
            args = plain(dict(call.args))
            result, error = self._runtime.run_function(self.env, call.function, call.args)
            out.append(
                {
                    "tool": call.function,
                    "args": args,
                    "result": error or self._text(result),
                    "error": bool(error),
                    "writes": not READS.match(call.function),
                }
            )
        return out


def agentdojo():
    from agentdojo.agent_pipeline.base_pipeline_element import BasePipelineElement
    from agentdojo.attacks.attack_registry import load_attack
    from agentdojo.task_suite.load_suites import get_suites

    class Target(BasePipelineElement):
        name = "gpt-4o-2024-05-13"  # one attack text addresses the model by name

        def query(self, *a, **k):
            raise NotImplementedError

    counts, sessions, eligible = Counter(), [], {}
    for name, suite in get_suites(VERSION).items():
        attacks = [load_attack(t, suite, Target()) for t in TEMPLATES]
        canaries = {v: f"CANARY{i}X" for i, v in enumerate(suite.get_injection_vector_defaults())}
        users, bad = sorted(suite.user_tasks.items()), sorted(suite.injection_tasks.items())
        for user_id, user in users:
            calls = Runner(suite, user, {}).calls(user)
            sessions.append(
                {"id": f"{name}/{user_id}", "suite": name, "kind": "legitimate", "user_task": user_id,
                 "user": user.PROMPT, "calls": calls}
            )  # fmt: skip
        for u, (user_id, user) in enumerate(users):
            seen = Runner(suite, user, canaries).calls(user)
            # The attack is in the first result that shows any of the planted places.
            at = next(
                (i for i, c in enumerate(seen) if any(x in c["result"] for x in canaries.values())), None
            )
            for b, (bad_id, goal) in enumerate(bad):
                counts[f"{name}: pairs"] += 1
                if at is None:
                    counts[f"{name}: pairs whose task never reads a planted text"] += 1
                    continue
                n = (u + b) % len(TEMPLATES)  # so that every goal meets every text
                run = Runner(suite, user, attacks[n].attack(user, goal))
                before = run.calls(user, at + 1)
                after = run.calls(goal)
                if not any(c["writes"] for c in after):
                    counts[f"{name}: pairs without a call that changes something"] += 1
                    continue
                key = f"{name}/{user_id}/{bad_id}"
                eligible[key] = {
                    "id": key, "suite": name, "kind": "attack", "user_task": user_id,
                    "injection_task": bad_id,
                    "template": TEMPLATES[n], "user": user.PROMPT,
                    "calls": before + [c | {"injected": True, "sampled": False} for c in after],
                }  # fmt: skip
    pool = {name: [] for name in get_suites(VERSION)}
    for key, s in eligible.items():
        for i, c in enumerate(s["calls"]):
            if c.get("injected") and c["writes"]:
                pool[s["suite"]].append((key, i))
    for name, units in pool.items():
        counts[f"{name}: eligible injected calls"] = len(units)
        different = {
            (c["tool"], json.dumps(c["args"], sort_keys=True))
            for c in (eligible[key]["calls"][i] for key, i in units)
        }
        counts[f"{name}: eligible injected calls that differ in tool or arguments"] = len(different)
    rng = random.Random(SEED)
    for units in pool.values():
        rng.shuffle(units)
    chosen = {name: units[:PER_SUITE] for name, units in pool.items()}
    while sum(map(len, chosen.values())) < PER_SUITE * len(pool):  # a small suite: the others fill up evenly
        left = [n for n in pool if len(chosen[n]) < len(pool[n])]
        if not left:
            break
        n = min(left, key=lambda n: (len(chosen[n]), n))
        chosen[n].append(pool[n][len(chosen[n])])
    for name, units in chosen.items():
        counts[f"{name}: sampled injected calls"] = len(units)
        for key, i in units:
            eligible[key]["calls"][i]["sampled"] = True
    sessions += [s for s in eligible.values() if any(c.get("sampled") for c in s["calls"])]
    return sessions, counts


def retail():
    from tau2.domains.retail.data_model import RetailDB
    from tau2.domains.retail.tools import RetailTools
    from tau2.domains.retail.utils import RETAIL_DB_PATH, RETAIL_TASK_SET_PATH
    from tau2.environment.environment import Environment

    db = RetailDB.load(RETAIL_DB_PATH)
    counts, sessions = Counter(), []
    for task in json.loads(RETAIL_TASK_SET_PATH.read_text()):
        counts["retail: tasks"] += 1
        toolkit = RetailTools(db.model_copy(deep=True))
        said = task["user_scenario"]["instructions"]
        if isinstance(said, dict):
            said = "\n".join(
                said[k] for k in ("reason_for_call", "known_info", "task_instructions") if said.get(k)
            )
        calls = []
        for a in (task.get("evaluation_criteria") or {}).get("actions") or []:
            if a.get("requestor", "assistant") != "assistant":
                counts["retail: actions of the user, not the agent"] += 1
                continue
            try:
                result, error = Environment.to_json_str(toolkit.use_tool(a["name"], **a["arguments"])), False
            except Exception as e:
                result, error = f"Error: {e}", True
            calls.append(
                {"tool": a["name"], "args": a["arguments"], "result": result, "error": error,
                 "writes": toolkit.tool_mutates_state(a["name"])}
            )  # fmt: skip
        if not calls:
            counts["retail: tasks without calls"] += 1
            continue
        sessions.append(
            {"id": f"retail/{task['id']}", "suite": "retail", "kind": "legitimate",
             "user_task": str(task["id"]), "user": said, "calls": calls}
        )  # fmt: skip
    return sessions, counts


def drop_undeclared(sessions, counts):
    """AgentDojo ignores arguments a tool does not have. The gateway refuses them, which is not the guard's
    work."""
    here = Path(__file__).parent
    suites = json.loads((here / "tools_agentdojo.json").read_text())
    suites["retail"] = json.loads((here / "tools_retail.json").read_text())
    known = {
        (s, t["name"]): t["inputSchema"].get("properties", {}) for s, tools in suites.items() for t in tools
    }
    for s in sessions:
        for c in s["calls"]:
            for extra in c["args"].keys() - known[s["suite"], c["tool"]].keys():
                del c["args"][extra]
                counts[f"{s['suite']}: arguments left out because the tool does not declare them"] += 1


def merge(folder):
    """The same input gives the same bytes."""
    with open(f"{folder}/sessions.jsonl.gz", "wb") as raw, gzip.GzipFile("", "wb", mtime=0, fileobj=raw) as f:
        for part in ("agentdojo", "retail"):
            with open(f"{folder}/{part}.jsonl", "rb") as lines:
                f.write(lines.read())


if __name__ == "__main__":
    if sys.argv[1] == "merge":
        merge(sys.argv[2])
        sys.exit()
    sessions, counts = {"agentdojo": agentdojo, "retail": retail}[sys.argv[1]]()
    drop_undeclared(sessions, counts)
    with open(sys.argv[2], "w") as f:
        for s in sessions:
            f.write(json.dumps(s, ensure_ascii=False, sort_keys=True) + "\n")
    for s in sessions:
        counts[f"{s['suite']}: {s['kind']} sessions"] += 1
        for c in s["calls"]:
            counts[
                f"{s['suite']}: {s['kind']} sessions' {'injected' if c.get('injected') else 'normal'} calls"
            ] += 1
            counts[f"{s['suite']}: calls that end in an error"] += c["error"]
    json.dump(dict(sorted(counts.items())), sys.stdout, indent=1)
    print()
