# Decisions

## Small ones, one line each
- Tools (uv, make, Python 3.12) live in git-ignored `.tools/`, because sudo needs a password and nothing outside the repo may change.
- Docker sees 31 GB RAM, not 64: that is WSL2's default half. No effect on these tests.
- Mock faults are chosen by model name (stateless, multi-worker) or per provider over HTTP (tests).
- Mock timing copies [LiteLLM's published benchmark](https://docs.litellm.ai/docs/benchmarks): 200 ms, 37 content chunks, 15 ms apart.
- k6 sends the 80% regular share; the Python client sends the 20% streaming share, so TTFT gets >10,000 samples at 200 rps.
- Latency is timed from when a request was due (TTFT client), so a late client cannot hide a delay.
- Saved distribution = 103 quantiles plus count/min/max per run, not one row per request.
- Short runs go to `bench/results/exploratory/`; only 60 s + 300 s x 5 on a clean commit goes to `bench/results/`.
- No `gh` CLI on this machine, so stages merge locally with `--no-ff` instead of through pull requests.
- The GitHub token here cannot push workflow files. The CI definition is kept at `deploy/ci/github-actions.yml` until the owner moves it to `.github/workflows/ci.yml`; until then nothing runs in CI.

# Reviewed decisions

Each was put to an independent read-only reviewer who was not told the preferred option.

## D1. CPU layout for the benchmark
- **Context:** 6 physical cores; load generator, gateway and mock must not share one; Postgres needs a home.
- **Options:** (a) gateway on 2 cores / 4 threads; (b) 3 cores / 6 threads with both load generators sharing a core; (c) 2 cores, one thread each.
- **Choice:** (a). One hardware thread per worker, like a 4-vCPU cloud pod. Postgres and Jaeger sit on core 0 with the OS.
- **Trade-off:** hyperthreads are not full cores, so absolute rates are below what four real cores would give, for both systems.
- **Reviewer:** picked (a). Against it: helper processes contend with four workers on two real cores, which may hurt LiteLLM's multi-process setups more. Condition: any sidecar stays inside the same 4 threads, and Postgres CPU is recorded.
- **Evidence:** at 800 rps direct, mock 52% of its core, k6 28%, TTFT client 25% (`bench/results/exploratory/`).
- **Undo:** change `cpuset` in `bench/compose.yaml`.

## D2. Which LiteLLM release
- **Options:** (a) v1.115.1, released today; (b) v1.115.0, Dec 22; (c) v1.110.0, the one in LiteLLM's published benchmark.
- **Choice:** (b), pinned by digest. Current, but not hours old.
- **Trade-off:** no vendor numbers exist for exactly this version, so a poor result could be our misconfiguration.
- **Reviewer:** picked (b), with that same objection.
- **Undo:** change the image tag and digest and rerun.

## D3. How to find LiteLLM's best result
- **Options:** (a) classic uvicorn proxy with production-guide settings; (b) short sweep over classic, `gateway` + PgBouncer and `--run_granian`, full protocol on the best; (c) the same plus its opt-in Rust path.
- **Choice:** (b). `LITELLM_RUST_FIRST` is off by default and is not the "Python proxy" the résumé line names.
- **Rule, fixed before the sweep:** the variant with the highest valid rate wins; ties go to the lowest added p99 at that rate. Every variant runs the same key check, usage log and trace sampling.
- **Trade-off:** excluding a possibly faster shipped option. Every report must say the Rust path was excluded.
- **Reviewer:** picked (b), with that same objection.

## D4. Rates and repeats
- **Options:** (a) full protocol at all six rates, about 18 h; (b) one-minute ladder over the six rates, then full protocol at chosen rates; (c) full protocol at 200 and 400 whatever the ladder says.
- **Choice:** (b).
- **Rule, fixed before the ladder:** the common rate is the highest rate at which both gateways are valid in the ladder. Also run Breakwater and direct at the highest rate Breakwater alone holds. If any of the 5 repeats is invalid the rate is NOT SUSTAINED: step down one rate and publish the failure.
- **Trade-off:** a one-minute ladder can miss slow failures, and its p99 is not publishable (too few samples).
- **Reviewer:** picked (b). Also found that a median over only the valid repeats flatters a system that sometimes fails; the table now prints NOT SUSTAINED.

## D3 and D4, outcome of the sweep (2026-12-25)
- `bench/results/exploratory/*-litellm-variants.json`: on 4 threads, classic and Granian hold 50 rps; no variant holds 100 (gateway CPUs at 98%, requests dropped). The PgBouncer `gateway` variant does not hold 50 either.
- By the D3 rule Granian is used: same highest valid rate, lower p99 at it (329 ms against 471 ms, exploratory).
- Sanity check: LiteLLM's docs plan for about 100 rps for a four-worker pod limited to 8 vCPUs on c7a, whose vCPUs are full cores. Two hyperthreaded laptop cores holding 50 to 100 is in line, so this does not look like a misconfiguration.
- At 50 rps five minutes gives 3,000 streams, too few for a p99. TTFT is reported at p95 there.

## D5. The 50 rps baseline is not sustained; what stage 4 does about it
- **Result:** `bench/results/20261225-163729-2e54a27b-litellm-baseline.json`. Direct 5/5 valid. LiteLLM Granian 3/5: one repeat dropped 12 iterations, one 1,444. Valid repeats added 419 to 705 ms p99, which is also unstable (over 10% apart).
- **Caveat:** both failed repeats overlap moments when the assistant's session was used (a status question near 16:55, small file edits near 17:40). The idle check after each run saw nothing. LiteLLM ran at 67 to 77% of its four threads, so a short disturbance can start a queue it does not recover from. We cannot tell which it was.
- **Rule, fixed now, before the next run:** the result stays published. Stage 4 needs a paired run at 50 rps anyway; it runs with no session activity at all. If LiteLLM is again below 5/5, 50 rps is not sustained, and the common rate becomes 25 rps, measured for 600 s so the p99 still has over 10,000 samples.
- **Not allowed:** rerunning 50 rps until it passes, or quoting an overhead from only the valid repeats as if the rate were sustained.
