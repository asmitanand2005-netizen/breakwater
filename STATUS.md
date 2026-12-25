# Status

**Now:** stage 3 is merged. Stage 5 (branch `stage-5-mcp`) is in review. Stage 6 (branch `stage-6`) is being reviewed before
its rules are frozen; the held-out set has not been opened.
**Next:** merge stage 5, freeze and run stage 6, merge it, write HANDOFF.md. Work happens in the worktree `.tools/bench-tree`.

## Stage 4 is skipped for now (owner, 2026-12-25)
The owner will start the comparison. Until then: run no benchmarks and quote no latency numbers.
When it is run, the owner's conditions are:
1. Find out first why LiteLLM cannot hold 50 req/s: workers, database logging, connection pools, CPU pinning, CPU use.
2. Give the system under test 3 physical cores. Record what each other role gets.
3. Test LiteLLM and Breakwater the same way, with the same features on.
4. If LiteLLM still is not stable, publish no comparison. Say so, and write what a fair rerun on a quieter machine needs.
5. Rule 3 in `CLAUDE.md`: label the systems A and B, fix the metrics and the pass rule first, reveal the names last.

Always: stay inside WSL. No Windows programs, nothing under /mnt/c.

| Stage | State |
| --- | --- |
| 1 Harness | done, evidence in docs/verification/stage1-* |
| 2 LiteLLM baseline | done: 50 rps not sustained on this laptop (3 of 5 repeats valid), see DECISIONS.md D5 |
| 3 Gateway core | merged, evidence in docs/verification/stage3-*; its benchmark is stage 4 |
| 4 Comparison | skipped for now, the owner will start it |
| 5 MCP gateway | in review |
| 6 Injection defence | built, in review before the freeze |
