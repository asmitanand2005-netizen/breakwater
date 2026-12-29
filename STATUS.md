# Status

**Now:** stages 1, 2, 3, 5 and 6 are merged into `main`. Nothing is running. Results and open ends are in [HANDOFF.md](HANDOFF.md).
**Branch `stage-7-evidence`:** failover test under load, CI, stage 4 layout, five-server check rerun. Waiting to be merged, which needs a green
CI run on its last commit. The first run failed on a real bug (HANDOFF.md).
**Next:** stage 4, started by the owner.

## Stage 4 is skipped for now (owner, 2026-12-25)
The owner will start the comparison. Until then: run no benchmarks and quote no latency numbers.
One exception, allowed by the owner on 2026-12-29: the failover test in `eval/failover/`, success rates only.
When it is run, the owner's conditions are:
1. Find out first why LiteLLM cannot hold 50 req/s: workers, database logging, connection pools, CPU pinning, CPU use.
2. Give the system under test 3 physical cores. The TTFT client shares a core with k6, and every run checks that neither was short of
   CPU. This is built (DECISIONS.md D17) but no load has run on it: start with the mock alone and settle the check's limits there.
3. Test LiteLLM and Breakwater the same way, with the same features on.
4. If LiteLLM still is not stable, publish no comparison. Say so, and write what a fair rerun on a quieter machine needs.
5. Rule 3 in `CLAUDE.md`: label the systems A and B, fix the metrics and the pass rule first, reveal the names last.

Before the first comparison the owner confirms or rejects the class "inconclusive" and decides what follows from such a run (DECISIONS.md D17).
Still missing for it: `make bench-litellm` (PLAN.md) and the A/B labels of condition 5.

The agent circuit breaker is decided after stage 4.

Always: stay inside WSL. No Windows programs, nothing under /mnt/c.

| Stage | State |
| --- | --- |
| 1 Harness | done, evidence in docs/verification/stage1-* |
| 2 LiteLLM baseline | done: 50 rps not sustained on this laptop (3 of 5 repeats valid), see DECISIONS.md D5 |
| 3 Gateway core | done, evidence in docs/verification/stage3-*; its benchmark is stage 4 |
| 4 Comparison | **not run**, the owner will start it |
| 5 MCP gateway | done, evidence in docs/verification/stage5-* |
| 6 Injection defence | done, evidence in docs/verification/stage6-*; guard frozen |
