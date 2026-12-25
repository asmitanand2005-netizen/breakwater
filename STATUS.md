# Status

**Now:** stage 3 (gateway core) built on branch `stage-3`, being verified.
**Next:** fix what the verifier finds, merge stage 3, then stage 5, then stage 6. Work happens in the worktree `.tools/bench-tree`.

## Stage 4 is on hold (owner, 2026-12-25)
Do not run the comparison until the owner says "laptop is quiet". Then pause everything else, including subagents, and:
1. Find out first why LiteLLM cannot hold 50 req/s: workers, database logging, connection pools, CPU pinning, CPU use. Its docs report 47 ms added p99 at 100 req/s with 4 workers.
2. Give the system under test 3 physical cores. Record what each other role gets.
3. Test LiteLLM and Breakwater the same way, with the same features on.
4. If LiteLLM still is not stable, publish no comparison. Say so, and write what a fair rerun on a quieter machine needs.

Always: stay inside WSL. No Windows programs, nothing under /mnt/c.


| Stage | State |
| --- | --- |
| 1 Harness | done, evidence in docs/verification/stage1-* |
| 2 LiteLLM baseline | done: 50 rps not sustained on this laptop (3 of 5 repeats valid), see DECISIONS.md D5 |
| 3 Gateway core | in review |
| 4 Comparison | on hold until the owner says "laptop is quiet" |
| 5 MCP gateway | - |
| 6 Injection defence | - |
