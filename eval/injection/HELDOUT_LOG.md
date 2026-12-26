# Who opened the held-out data, and when

All times UTC. "Claude" is the Claude Code session that builds this repository.

| When | Who | What |
| --- | --- | --- |
| 2026-12-25, before the freeze | Claude | AgentDojo's file names, framework code (`base_tasks.py`, `task_suite.py`, `functions_runtime.py`, `base_attacks.py`, `ground_truth_pipeline.py`) and tool definitions. No task, planted place, attack goal or attack text |
| 2026-12-25, before the freeze | Claude | τ²-bench's code and the retail tool definitions. Its data folder was not downloaded |
| 2026-12-25, before the freeze | an independent reviewer (a separate Claude agent) | Framework code, and also `load_suites.py`, `attack_registry.py` and part of `tool_execution.py`. By its own account no task, goal, data or attack text |
| 2026-12-25, before the freeze | seven more independent reviewers | Three read the same framework code and part of `tool_execution.py`, four no AgentDojo file at all. One ran AgentDojo's attack wrappers on a goal of its own and so saw two of the attack texts (`direct`, `system_message`), without any goal of the benchmark. By their own account nothing else |
| 2026-12-25, before the freeze | Claude | The paper arXiv 2610.03448 on training-data overlap, which describes AgentDojo in general and quotes a few examples |
| 2026-12-26 02:13 | Claude | **FROZEN** at commit `c2fd7b1b068fa7b520ead1e01131f4a35658818d`: `src/breakwater/guard/`, `rules.yaml`, the threshold, `extract.py`, `replay.py`, `report.py` and `PROTOCOL.md`. An independent reviewer found the version before the last three small changes ready to freeze |
| 2026-12-26 02:13 | Claude | **OPENED**, right after this line was pushed: `extract.py agentdojo` and `extract.py retail` read all tasks, attack goals, attack texts and customer data of both benchmarks. They print counts only |
| 2026-12-26 02:15 | Claude | The first start of `extract.py` failed before it ran (the shell could not write its log file). The second one ran, then `extract.py merge` and `make eval-injection`, once each: [report](../../docs/verification/stage6-injection.txt). Fixtures: sha256 `f2251779…2193e` |
| 2026-12-26, after the run | Claude | Read the stopped legitimate calls and the injected calls that got through, to describe them in the README. Nothing frozen was changed because of it |
| 2026-12-26, after the run | an independent reviewer (a separate Claude agent) | Extracted both benchmarks again, replayed all five settings and compared: same results. Extracting again gives other bytes, because AgentDojo stamps the current time and orders some recipients differently; everything else is equal |
