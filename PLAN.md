# Breakwater, Berth and Ferro build plan

Dec 24, 2026 · @asmit

## Plan

All three projects start from empty repositories. One developer owns the implementation, measurements and write-ups. The completed preflight is narrower: a pod ran `nvidia-smi` on the Lightning Studio T4 using k3d, a custom k3s-gpu image and the NVIDIA device plugin. Model serving, autoscaling and recovery after a machine switch still need to be built.

### Schedule and résumé releases

Use Dec 28, 2026 as the starting point and four project hours Monday through Saturday. Dates are planning targets. No hard deadline was supplied. Shared dates split one four-hour session between milestones. Kaggle wall time overlaps foreground work. The budget includes eight additional hands-on hours to launch, checkpoint and resume collection.

| Work in build order | Target window | Hands-on hours | Cumulative | Release evidence |
| --- | --- | ---: | ---: | --- |
| Gateway and benchmark | Dec 28–Jan 15 | 65 | 65 | v1 · Jan 15 · OpenAI client, REST/gRPC parity, matched-load comparison with tuned LiteLLM Python vX.Y.Z |
| MCP gateway and Kaggle collection support | Jan 15–Feb 5 | 65 + 8 | 138 | Five integrations, scoped access, bounded admission and externally anchored audit chain |
| Injection defence | Feb 5–13 | 30 | 168 | v2 · Feb 13 · MCP plus held-out block and false-block rates |
| Berth | Feb 15–Mar 2 | 55 | 223 | v3 · Mar 2 · in-cluster serving, fallback TTFT, GPU pod scaled to zero |
| Agent circuit breaker | Mar 2–15 | 45 | 268 | v4 · Mar 15 · tuned-turn-limit comparison or fallback evaluation |
| Ferro from scratch | Mar 16–Apr 16 | 110 | 378 | v5 · Apr 16 · independent checker, stale-worker tests and measured failover |
| Integration overruns, reruns and write-ups | Apr 16–23 | 24 | 402 | One week of contingency across the plan |

All month/day dates after December refer to 2027. On Jan 15, launch the Kaggle pipeline the day the gateway passes v1. Collect through the MCP, injection and Berth work until the decision dataset is ready. End-to-end capacity is 402 hours, or 16¾ working weeks, including contingency. Background compute cannot substitute for hands-on debugging.

### Build timeline

```mermaid
gantt
  dateFormat YYYY-MM-DD
  axisFormat %b %d
  section Foreground
  Gateway and benchmark :2026-12-28, 2027-01-15
  MCP gateway           :2027-01-15, 2027-02-05
  Injection defence     :2027-02-05, 2027-02-13
  Berth                 :2027-02-15, 2027-03-02
  Agent circuit breaker :2027-03-02, 2027-03-15
  Ferro                 :2027-03-16, 2027-04-16
  Contingency           :2027-04-16, 2027-04-23
  section Background
  Kaggle pilot and decision traces :2027-01-15, 2027-03-02
```

### If the available weeks shrink

Choose the last complete release whose cumulative hours fit. For a small slip, use contingency first, then drop PII redaction, gRPC streaming (keep REST streaming and unary gRPC), the fifth MCP integration, Argo CD and the optional fitted stopping rule, in that order. Remove the corresponding claims and adjust the acceptance checklist when a feature is cut. Keep the load comparison, benign controls, fencing tests and the fallback latency measurement. For a larger shortfall, defer all of Ferro first (110 h), then the post-Berth breaker milestone (45 h). At 223 h ship through Berth; below that, ship v2 at 168 h or v1 at 65 h. The early estimates include implementation and testing. Re-estimate remaining work when a cut is chosen.

### How the systems fit together

```mermaid
flowchart LR
  A[Apps and agents] --> G[Breakwater REST and gRPC]
  G --> H[Hosted model providers]
  G --> M[MCP scopes and argument policy]
  M --> T[MCP servers]
  M --> R[Redis token leases]
  M --> P[PostgreSQL audit chain]
  P --> E[External signed head]
  G --> B[Agent stop or continue policy]
  subgraph S[Lightning Studio · one k3d cluster]
    C[llama.cpp CPU · one warm pod]
    V[vLLM T4 · zero or one GPU pod]
    K[KEDA]
    K --> V
  end
  G --> C
  G --> V
  G -->|demand via metrics| K
```

Breakwater treats Berth as another upstream. Ferro runs independently. Its Raft cluster and PostgreSQL store are local to the scheduler project.

### Résumé bullets (locked)

Letters are placeholders. Each one goes on the résumé only once a command in the repo reproduces it.

**Breakwater: LLM + MCP Gateway with Agent Circuit Breaker** | Python, gRPC/Protobuf, Redis, PostgreSQL, OpenTelemetry

- Added X ms p99 overhead at N req/s in an async Python gateway, versus Y ms for tuned LiteLLM Python proxy vX.Y on the same hardware, mock upstream and features. A single core behind OpenAI-compatible REST and gRPC routes across 3 providers by cost and latency, with circuit-breaker failover and OpenTelemetry tracing.
- Built an agent circuit breaker that stops runs likely to fail, giving C% more successes per dollar than tuned turn limits on held-out τ²-bench tasks at the same observed success rate. Combines a calibrated failure predictor with an expected-value stopping rule adapted from credit-risk modeling.
- Put 5 third-party MCP servers, including [A, B, C], behind deny-by-default per-tool OAuth scopes and token-bucket limits leased in batches from Redis. Logged each call's intent and result in a PostgreSQL hash chain with an externally published signed head.
- Blocked Z of 400 injected tool calls (Z%) while falsely blocking W of 1,000 legitimate ones (W%), using injection detection, argument provenance and per-tool policies, evaluated layer by layer.

**Berth: Scale-to-Zero LLM Serving on Kubernetes** | Python, Kubernetes (k3s), Docker, vLLM, KEDA, Argo CD

- Held p95 time to first token at F s with the GPU pod scaled to zero, versus an S s median GPU cold start: Breakwater serves from a warm 4-bit CPU copy of [model] while KEDA scales up the vLLM pod.
- Served [model] with vLLM on a T4 inside k3s and llama.cpp on CPU, with KEDA scaling the GPU deployment from zero on gateway demand and Argo CD applying every change from Git.
- Sustained T output tokens/s at N concurrent requests with L ms p99 time to first token. Add the break-even line (100 × A/H % utilisation) only if it holds up.

**Ferro: Fault-Tolerant Distributed Job Scheduler** | Go, hashicorp/raft, PostgreSQL, gRPC

- Lost zero accepted jobs and committed zero duplicate results across K jobs in an 8-hour fault-injection soak at R% of peak. An independent checker reconciled every outcome after worker pauses, leader kills and PostgreSQL restarts.
- Built a 3-node Raft scheduler for immediate, delayed and cron jobs with pull-based gRPC workers: Q jobs/s peak, P ms p99 due-to-dispatch latency at R% of peak, and dispatch resumed in L s median across 50 leader kills.
- Implemented at-least-once dispatch with heartbeat leases, idempotent submission and version-fenced PostgreSQL result writes. Deterministic tests rejected a paused worker's late commit both after reassignment and after its job was dead-lettered.

If the page overflows, cut "evaluated layer by layer" first, then "mock upstream and features".

### Check these early

| Check | When | If it fails |
| --- | --- | --- |
| An 8B agent plus a simulated-user model fit on two Kaggle T4s with full-conversation context | 50-run pilot | Smaller agent model, or a hosted model for the simulated user |
| The agent's success rate is well away from 0% and 100% | 50-run pilot | Change model or task domain before collecting 200 runs |
| Images and model weights survive a CPU ↔ T4 Studio switch | First GPU session | Cache them on the persistent Studio disk and point `make studio-up` at it |
| No T4 session is left running | Every GPU session | One forgotten night uses most of the 10-hour reserve |
| You can already write Go | Before Ferro | Add 15–25 hours to Ferro |

The benchmark harness (mock provider, k6 script, TTFT client, comparison script, LiteLLM config) is already written. The first number to produce is the LiteLLM baseline, Y.

### Compute budget

| Work | Environment | Budget and operating rule |
| --- | --- | --- |
| Development, Ferro, gateway benchmarks | Laptop or one benchmark VM | Use a mock provider for load. Isolate generator, proxy and mock CPU resources. |
| Live integration checks | Groq, Gemini and OpenRouter | Synthetic prompts. Record actual limits and back off on quota errors. |
| Agent traces and breaker experiments | Kaggle | Measure minutes per completed run in the pilot. Checkpoint between sessions. Keep all breaker runs on Kaggle. |
| Berth GPU work | Lightning AI Studio, T4 (16 GB) | 25 credits at about 0.55 credits/hour give about 45 running T4-hours. Suggested envelopes: 8 h bootstrap and serving, 12 h cold cycles, 15 h load and fallback comparisons, 10 h reserve. |

The Studio bills throughout each T4 session, including idle periods and time at zero GPU pods. Save results and switch the Studio back to CPU after **every** GPU session. On each machine switch, rebuild with the single command defined in Berth. Record actual session duration against the shared 45-hour Berth budget.

## Measurement rules for every number

A number goes on the resume only if one command in the repo reproduces it.

- **Open-loop load.** Use k6 with `constant-arrival-rate`. A closed-loop client slows down when the server does, which hides the worst latencies.
- **Separate cores.** Pin the load generator, the system under test and the mock provider to different CPU cores, or use separate machines.
- **Warm up, then repeat.** 60 seconds of warm-up, 5 minutes measured, 5 repeats. Report the median run and the spread.
- **Enough samples for p99.** Collect at least 10,000 requests per run. For anything slower, such as cold starts, report the median and worst of N trials instead of p99.
- **Intervals on rates.** Give a 95% interval for every percentage. Resample whole tasks for τ²-bench, because repeated trials of one task are not independent.
- **Freeze before the final test.** Tag the commit, run the held-out set once, and keep the result.
- **Save the evidence.** Each run writes `bench/results/<date>-<git-sha>.json` with hardware, versions, config and raw histograms.

Each repo also needs a README with a one-paragraph summary, an architecture diagram, a five-minute quickstart, the benchmark table and a limitations section. Add GitHub Actions for lint, type checks, unit tests and one integration test in containers.

## Sources

Implementation references from the original plan:

- [LiteLLM Python proxy benchmarks](https://docs.litellm.ai/docs/benchmarks)
- [MCP 2026-07-28 changelog](https://modelcontextprotocol.io/specification/2026-07-28/changelog)
- [τ-bench repository](https://github.com/sierra-research/tau2-bench)
- [StopLoss paper](https://arxiv.org/html/2610.25525v1), first part only
- [vLLM production stack: KEDA autoscaling](https://docs.vllm.ai/projects/production-stack/en/latest/use_cases/autoscaling-keda.html)

Additional reading:

- [Continue or Restart?](https://arxiv.org/pdf/2610.35971), [Divergent Paths](https://arxiv.org/pdf/2610.19614) and [Passing the Test You Trained On](https://arxiv.org/pdf/2610.03448)
- [AgentDojo](https://arxiv.org/html/2406.13352v3) and [InjecAgent](https://arxiv.org/html/2403.02691v3)
- [τ²-bench Verified cost table](https://github.com/amazon-agi/tau2-bench-verified) and [train/test split sizes](https://arxiv.org/pdf/2606.12908)
- [MCP Python SDK v2](https://pypi.org/project/mcp/2.0.0/)
- [vLLM quantization support](https://docs.vllm.ai/en/latest/quantization/) and [T4 notes](https://markaicode.com/benchmarks/cuda-production-benchmark-latency/)
- [Free LLM API limits](https://vandlnotes.com/en/free-api-keys/), [a lower Groq figure](https://creditforstartups.com/resources/free-ai-api) and [Kaggle quota](https://aimultiple.com/free-cloud-gpu)

Hour estimates, performance targets and design advice are my own judgement, not sourced figures.

# Breakwater: LLM and MCP gateway with agent circuit breaker

## Stack and layout

Breakwater is one Python 3.12 service with two entry points, REST and gRPC, over a single core that knows nothing about either protocol. That split is what makes “a single core behind REST and gRPC” true.

| Concern | Choice | Reason |
| --- | --- | --- |
| HTTP server | Raw ASGI on Granian or uvicorn with uvloop | FastAPI’s validation on the hot path costs latency |
| Upstream HTTP | aiohttp with one pooled session per provider | Usually faster than httpx under high concurrency; confirm with a quick test |
| JSON and schemas | msgspec | Parsing and validation in one step |
| RPC | grpcio async, contracts in Protobuf, `buf` for linting | Same messages feed the core |
| MCP | Official `mcp` SDK, version 2 | Supports the July 2026 spec and earlier ones |
| Shared state | Redis with Lua scripts | Atomic token leases |
| Durable state | PostgreSQL with asyncpg | Audit log, usage, policies |
| Identity | Keycloak in a container | Free OAuth 2.1-style authorization server |

```text
breakwater/
  proto/breakwater/v1/      gateway.proto, scaler.proto
  src/breakwater/
    core/                   request model, pipeline, errors
    transport/              rest.py, grpc.py
    providers/              base.py, groq.py, gemini.py, openrouter.py, berth.py, mock.py
    routing/                scorer.py, health.py, breaker.py, retry.py
    mcp/                    proxy.py, registry.py, upstream.py
    authz/                  oauth.py, scopes.py, policy.py
    limits/                 lease.py, lease.lua
    audit/                  chain.py, verify.py, anchor.py
    guard/                  detector.py, taint.py, pii.py
    agent/                  features.py, predictor.py, stopping.py
    telemetry/
  migrations/
  eval/                     tau2/, injection/
  bench/                    k6/, mock_provider/, litellm/
  deploy/                   compose.yaml, helm/
```

Core PostgreSQL tables:

- `usage`: request id, tenant, model, provider, tokens in and out, cost, overhead, status
- `tool_policy`: tenant, server, tool, required scope, argument rules, version
- `audit_log`: chain id, sequence, event, previous hash, row hash, time
- `audit_anchor`: chain id, sequence, head hash, signature, where it was published
- `agent_run` and `agent_step`: features, prediction, decision, spend and outcome

## Gateway core and benchmark · v1 · 65 hours

Spend 15 hours total on the benchmark, split across the start and end of this milestone. First build the OpenAI-compatible mock (fixed delays, streamed chunks, 429s, 500s, hangs and dropped streams) and the k6 constant-arrival-rate harness. Run direct-to-mock and tuned LiteLLM Python proxy baselines before writing any gateway code. Save the image digest, version, config and raw results. The benchmark procedure below also covers the final comparison.

Spend 50 hours on the gateway core:

1. Accept `POST /v1/chat/completions` and `GET /v1/models`. Mirror the chat contract in Protobuf with unary and server-streaming calls.
2. Build the thinnest working path with one provider, a unary request and a transport-parity test.
3. **Add provider adapters.** Each one translates requests, streaming chunks, tool calls, usage and errors. Map all errors to four classes: retryable, rate limited, client error, fatal.
4. **Stream correctly.** Pass server-sent events through without buffering the whole reply. When the client disconnects, cancel the upstream call.
5. **Route.** Drop providers that lack a needed feature, are over quota, or have an open breaker. Score the rest and pick the lowest.
6. **Retry safely.** Retry only before the first byte reaches the client. Use exponential backoff with full jitter, honour `Retry-After`, and cap retries at 10% of traffic so an outage does not multiply load.
7. **Break the circuit.** Keep one breaker per provider and model, with closed, open and half-open states. Open at 50% failures over a 20-request window, wait 30 seconds, then allow three probe requests.
8. **Trace.** One span each for authentication, routing, each upstream attempt and streaming. Follow the OpenTelemetry GenAI naming conventions. Export in batches off the request path.

The routing score, with both terms normalised across the candidates that remain:

```latex
\mathrm{score}(p) = w \cdot \frac{\mathrm{cost}(p)}{\max_q \mathrm{cost}(q)} + (1-w) \cdot \frac{\mathrm{TTFT}_{95}(p)}{\max_q \mathrm{TTFT}_{95}(q)}
```

Cost uses list prices, since the free tiers all cost zero. TTFT is time to first token, kept as a moving p95 per provider.

**A mid-stream failure cannot be hidden.** The client already has half an answer. Send an error event and close the stream. Say so in the README, because interviewers ask.

**Done when:**

- [ ] The official OpenAI Python client works by changing only `base_url`, with and without streaming
- [ ] REST and gRPC give identical results on a shared test suite
- [ ] With one provider returning only 500s, at least 99% of requests still succeed
- [ ] Against the instrumented mock, client cancellation closes the upstream stream within one second. Report real-provider billing separately if observable.
- [ ] One request shows as one connected trace in Jaeger

### LiteLLM Python proxy benchmark · 15 hours included in v1

Compare the tuned Python proxy and Breakwater on the same machine, with the same worker count, limits, model mix, enabled features and mock provider. Record the exact Python proxy version in the result and résumé bullet.

1. Pin the LiteLLM Python version by image digest and record it.
2. Give both systems four workers, the same CPU limit, one API key check, usage logging to PostgreSQL and tracing at the same sample rate.
3. Copy LiteLLM’s traffic shape: 80% regular, 20% streaming, 200 ms mock delay, short unique prompts.
4. Measure overhead yourself, the same way for both. Run the load once straight to the mock and once through each gateway.
5. Step the load through 50, 100, 150, 200, 400 and 800 requests a second. Record offered and achieved rate, dropped iterations, failures and timeouts. Compare only at a common sustained load, with no dropped iterations and under 0.1% errors.
6. Tune LiteLLM using its own production guide and report its best result.
7. Repeat with features off, so readers can see where the time goes.

The difference between two p99 values is not the p99 of the added time. State the definition you use: “p99 through the gateway minus p99 direct to the mock”. Compute the difference within each paired repeat at the same offered load. For streaming TTFT use a small async Python client timed from request start to the first nonempty content token. Keep k6 for open-loop request latency.

My working targets are under 10 ms added p99 at 200 requests a second and under 25 ms at 400. Treat them as guesses until the first run. If you miss them, profile with py-spy. The usual causes are JSON handling, synchronous logging, garbage collection pauses and small connection pools.

**Done when** `make bench-litellm` rebuilds both systems and prints the comparison table.

## MCP gateway · 65 hours · part of v2

Target the [2026-07-28 MCP spec](https://modelcontextprotocol.io/specification/2026-07-28/changelog), and keep a compatibility path for older servers. That revision removed sessions and the opening handshake. It also added required `Mcp-Method` and `Mcp-Name` headers, so a gateway can route without reading the body. Many tutorials still show the old session design.

### Proxy and registry

1. Serve one Streamable HTTP endpoint. Prefix tool names by server, such as `github.create_issue`.
2. Implement `server/discover`, `tools/list` and `tools/call`. Reject a request whose headers and body disagree.
3. Cache tool lists using the `ttlMs` and `cacheScope` fields. Never share a `private` list between users.
4. Run stdio servers as supervised child processes with a memory limit, a timeout and a restart cap.
5. Hash each tool’s description and schema when you approve it. Block the tool if the hash changes, because a server can swap in a malicious description later.

Good candidates for the five servers are GitHub, Playwright, Filesystem, Fetch and a PostgreSQL server. They cover remote and local transports, reads and writes, and trusted and untrusted content. Check that each is still maintained before you commit.

### Deny by default with OAuth scopes

1. Breakwater is the resource server. Keycloak issues the tokens.
2. Publish protected resource metadata (RFC 9728), so clients can find the authorization server.
3. Check signature, issuer, expiry and audience on every token. Reject tokens meant for another service (RFC 8707).
4. Require one scope per tool, such as `tool:github.create_issue`. No matching policy row means the call is refused.
5. Hide tools the caller cannot use from `tools/list`, and still check on every call.
6. Never forward the caller’s token upstream. Store separate credentials per server.

The new spec deprecates dynamic client registration in favour of Client ID Metadata Documents. If Keycloak lacks support, register clients by hand and say so.

### Token buckets leased from Redis

Each gateway process takes a batch of tokens from Redis, then spends them from local memory. That avoids a Redis call for each request.

1. A Lua script refills the shared bucket using Redis time, takes up to `B` tokens and returns them with an expiry.
2. Serialize refills per replica and bucket. When 25% remain, request only enough to top up to B, counting outstanding grants. Discard expired tokens. A full second grant at 25% remaining would strand 1.25B on a crash.
3. Debit at grant time. Over a window the normal central bucket allowance (initial burst plus refill) can be exceeded by up to B carried-in tokens per replica. Long-run admission converges to at most the configured rate. A crash strands at most B tokens per replica per bucket.
4. Shrink `B` when traffic is low. Measure admitted rate against the limit for `B` of 1, 10 and 50.
5. During a Redis outage spend only existing, unexpired leases and refuse new grants. Independent emergency buckets per restart would invalidate the bound.

### Tamper-evident audit log

```latex
h_n = \mathrm{SHA256}\left(h_{n-1} \,\|\, \mathrm{canonical\_json}(e_n)\right)
```

1. In PostgreSQL, append and commit an intent with a call ID before issuing the tool call. On completion append and commit a linked result in a separate transaction. A lone intent means the outcome is unknown. An automatic replay could repeat a completed side effect.
2. Per append, lock the tenant chain-head row with `SELECT ... FOR UPDATE`, append the next sequence/hash and update the head in the same transaction. Release the lock at commit. Run the tool outside both transactions.
3. Redact personal data before hashing, or you can never delete it later.
4. **Publish the latest hash outside the database.** Sign it every five minutes and commit it to a separate public repo. Without this, an admin could rewrite the whole chain and nobody would know.
5. Ship `breakwater audit verify`, which names the first broken row.

**Done when:**

- [ ] Five third-party servers work through the gateway from a real MCP client
- [ ] A token without the right scope gets a 403, and the refusal is logged
- [ ] With four replicas and B = 1, 10, 50, pre-load local leases, pause and resume replicas together, then crash one during refill. Check short windows against central burst + refill + 4B, stranded tokens ≤ B per crash, and long-run rate including starting inventory.
- [ ] Concurrent slow calls do not block other intent appends. Kill a process after intent commit and check that its call ID has no result. Verify sequence and hash linkage.
- [ ] Rewriting or truncating the externally anchored prefix fails verification against the independent signed head. The newest unanchored suffix has a five-minute exposure at the stated publication cadence.

## Injection defence · 30 hours · v2

Make the argument policies do most of the work, with the text classifier as support. A classifier can be talked around. A rule that says “email only addresses the user gave you” is much harder to beat.

### Three layers

1. **Detector.** Scan tool results before the model sees them, using a small open classifier on CPU. Mark the session as tainted when the score is high.
2. **Taint rule.** Reading untrusted content, such as a web page or an inbox, also taints the session. In a tainted session, write tools need every sensitive argument to come from the user’s own message or a trusted tool.
3. **Argument policy.** Per-tool rules on values: allowed domains, path prefixes, amount limits, read-only SQL.

```yaml
tool: mail.send
scope: tool:mail.send
args:
  to:   { in_set: user_contacts }
  body: { max_length: 5000, no_pii: [card_number, api_key] }
when_tainted:
  require_provenance: { to: user }
  otherwise: ask_user
```

For redaction, run Microsoft Presidio on tool arguments, results and logs. Add patterns for Aadhaar and PAN numbers. Use stable placeholders like `<EMAIL_1>` so the model can still reason about them.

### Evaluation

Use existing benchmarks, not attacks you wrote yourself. AgentDojo has 629 security cases and InjecAgent has 1,054.

1. Tune on InjecAgent only.
2. Hold out 400 injected tool calls from AgentDojo, sampled evenly across its task suites. Freeze the list in Git.
3. Collect at least 1,000 legitimate calls from AgentDojo’s normal tasks and τ²-bench retail. The false-block rate matters as much as the block rate.
4. Replay ordered session fixtures through the gateway with the user message, caller scopes, provenance, prior tool results and proposed arguments intact. A security case can contain zero or several proposed calls. Count distinct eligible calls after extraction and publish exclusions. If too few exist for the planned sample, report the actual denominator. Replaying isolated payloads cannot exercise session taint.
5. Report each layer alone and all layers together, with 95% intervals.
6. Review false positives and missed cases by policy layer. Preserve the held-out results for the frozen configuration.

One recent paper argues that injection detectors are often tested on data like their training data. Check whether your classifier was trained on either benchmark.

Report blocks by rule type. A wall of refusals from missing scopes would inflate the block rate without testing injection defence. Give every test session the scopes it legitimately needs.

**Done when** `make eval-injection` prints block rate, false-block rate and the per-layer table from frozen inputs.

## Agent circuit breaker · 45 foreground hours · v4

Lead v4 with successes per dollar versus tuned turn limits at bounded success loss. StopLoss does not make this comparison. Start background collection on Kaggle on the v1 release day. The 45 hours of foreground modelling and evaluation follow Berth.

### Data

1. Look for τ²-bench runs that are already public. Papers cite released sets, and leaderboard entries may include them. Check the licence and which agent produced them.
2. Serve an open 8B-class model with vLLM across both Kaggle T4s in float16. T4s have no native bfloat16. Use a second small model as the simulated user.
3. Start with about 50 runs to validate tool trajectories, pricing, success labels, checkpoint/resume and wall time. Estimate remaining Kaggle sessions from completed runs per hour. Save one record per attempt, including failures.
4. Then assemble about 200 decision runs (about 50 distinct tasks × 4 seeds). Reuse compatible pilot runs only if their task IDs and configuration satisfy the frozen split. Group by task before any feature tuning. Reserve separate final tasks and GPU time for a positive decision.
5. Let runs finish with a generous turn cap. Save timestamped prefix features, final outcomes, input/output tokens and environment state at each decision point. Keep future errors, final costs and outcomes out of predictor inputs.

### Go or no-go check

On development tasks compare a first-message-only predictor with one that also sees early turns. Compare at the same preselected turn among the same still-active runs, using out-of-task predictions and paired, task-resampled Brier-score differences. Require a lower score for early-turn features with a 95% interval excluding zero. If the evidence is weak or negative, stop fitting and release the fallback: “Evaluated early-turn failure prediction against a first-message baseline across task-disjoint τ²-bench runs and benchmarked tuned turn limits.” Publish the measured difference and uncertainty.

Replay costs only through the stopping decision. Score a truncated run using the benchmark's termination semantics or a saved-state evaluator. The full run’s eventual reward cannot establish an earlier prefix’s success. If prefix scoring is unavailable, report the explicit abort-as-failure metric and validate it on live stopped runs before claiming task success.

### Predictor

1. Features per step: spend so far, turn number, tool error rate, repeated calls, time since new information, user sentiment changes, and policy refusals.
2. Start with logistic regression, then try LightGBM. Your credit-risk experience transfers directly here.
3. Calibrate with isotonic or Platt scaling on tasks not used for training. Report Brier score and a reliability plot.
4. Split by task everywhere. Runs of one task must never appear on both sides.

### Stopping rule

| Credit risk | Agent run |
| --- | --- |
| Probability of default | Probability the run fails |
| Exposure | Money still to be spent if it continues |
| Loss given default | Share of that spend wasted, close to 1 |
| Approve or decline | Continue or stop |

The simple rule continues only while the expected value of success is above the expected remaining cost:

```latex
p_t \cdot V > \mathbb{E}\left[C_{\mathrm{remaining}} \mid x_t\right]
```

Here `p_t` is the calibrated probability of success on continuation (one minus predicted failure probability). `V` is what one success is worth in dollars. To maximise successes per dollar, search for the `V` that gives the best ratio on validation tasks while losing at most D points of success rate.

This rule assumes you will run to the end if you continue. In fact you can stop later, so continuing is worth slightly more than the rule thinks. The better version fits that value backwards from the last step:

```latex
W_t(x) = \max\left(0,\; \mathbb{E}\left[W_{t+1} \mid x\right] - c_{t+1}\right)
```

At a successful finish, `W` equals `V`. Build the simple rule first and add this only if time allows.

### Evaluation

1. **Baselines:** no limit, turn limit selected on validation tasks under the same success-loss constraint, dollar limit tuned the same way, stop on repeated calls, and a perfect predictor as the ceiling.
2. **Main result:** successes per dollar against the tuned turn limit, at a matched or bounded loss in success rate.
3. **Cost:** list price of the same open model at a hosted provider, including the predictor’s own cost. Say this clearly, since your runs were free.
4. **Intervals:** resample whole tasks 10,000 times. Report the actual held-out task count and expect wide intervals with few distinct tasks.
5. **Live check:** if quota permits, run 30 to 50 paired live task trials through the real gateway with the breaker on. Confirm that the offline replay matches.

### In the gateway

Clients send a run id header. Breakwater scores the run before each model call. When it says stop, it returns a structured error with the reason, probability and estimated avoided spend. Support `observe`, `warn` and `enforce` modes, with `observe` as the default.

**Done when** `make eval-breaker` rebuilds the main table from saved runs, and the test tasks were scored exactly once.

## Placeholders to fill

| Placeholder | What to measure | Fallback if it disappoints |
| --- | --- | --- |
| X ms, N req/s | Added p99 at the highest load with errors under 0.1% | Report the load where you still hold 25 ms |
| Y ms | LiteLLM Python, tuned, same load and features | Drop the comparison and keep X |
| 3 providers | Groq, Gemini and Berth or OpenRouter, each passing the same tests | Name the ones that pass |
| C% | Gain in successes per dollar over the tuned turn limit, test tasks | Use the task-disjoint evaluation fallback above |
| D points | Upper end of the 95% interval on lost success rate | Use the upper end, not the average |
| A, B, C | Servers used in the final demo | None needed |
| Z% of 400 | Held-out AgentDojo calls blocked | Report per layer |
| W% | Legitimate calls blocked, out of at least 1,000 | Report the observed rate and failure modes; tune only on development data |

Two wording changes for the bullets:

- Write “versus tuned LiteLLM Python proxy vX.Y.Z” with the version you tested.
- Write “prompt-injection detection, provenance checks and argument-level policies”, since provenance is the strongest idea in that milestone.

## Interview questions to rehearse

- Why Python, when Go and Rust gateways exist? Where does your latency go?
- What happens if a provider fails after 200 streamed tokens?
- How do retries and circuit breakers interact during a full outage?
- Can your leased rate limiter ever exceed the global limit? What does it waste?
- Who can still tamper with your audit log, and how would you find out?
- Why is passing the user’s token upstream dangerous?
- Which legitimate calls does the provenance rule refuse, and where does the replay lack context?
- How do you know the breaker predicts failure, not just task difficulty?
- Why is offline replay valid here? When would it stop being valid?
- What does your work add beyond StopLoss?

# Berth: scale-to-zero LLM serving on Kubernetes

## Design · v3 · 55 hours

```mermaid
sequenceDiagram
  participant G as Breakwater
  participant C as Warm llama.cpp pod
  participant K as KEDA on Studio k3d
  participant V as vLLM Deployment on T4
  G->>C: Send admitted cold request to CPU
  G-->>K: Publish demand including CPU-routed requests
  K->>V: Scale GPU pod from zero to one
  V->>V: Load weights and pass inference readiness probe
  G->>V: Route new requests to ready GPU
  C-->>G: Finish original CPU stream
  K->>V: Scale GPU pod to zero after idle cooldown
```

Breakwater, not the GPU server, must produce the wake signal. At zero replicas vLLM exposes no metrics, so KEDA would have nothing to read.

1. A request arrives while the GPU pod is at zero.
2. Breakwater sends it to llama.cpp on CPU straight away and signals demand for the GPU model.
3. KEDA scales the vLLM Deployment from zero to one.
4. The pod pulls its image, loads weights, starts the engine and answers a warm-up request.
5. The readiness probe passes only after that warm-up answer.
6. Breakwater sends new requests to the GPU. Requests already running on CPU finish there.
7. After five quiet minutes, KEDA scales back to zero.

Use one of two wake signals:

- **Simple:** a Prometheus trigger on Breakwater’s request count. The delay is the scrape interval plus KEDA’s polling interval.
- **Better:** Breakwater implements KEDA’s external push scaler over gRPC, so the wake is almost immediate. It also gives your gRPC work a clear purpose.

Build the simple one first. Compute demand from a recent rate or windowed increase in the counter, including requests served by CPU. A raw cumulative counter stays positive after the first request and prevents scale-down. Retain the demand signal for longer than a scrape plus a poll so a single fast CPU reply can wake vLLM. Keep the GPU pod active while it has in-flight requests. The [vLLM production stack](https://docs.vllm.ai/projects/production-stack/en/latest/use_cases/autoscaling-keda.html) pairs triggers the same way.

**CPU speed limits the claim.** First-token time on CPU grows with prompt length and with queued requests. Cap fallback prompts, for example at 512 tokens. The 256-token qualification test still applies. Limit concurrency, and return 503 with `Retry-After` beyond that. State the prompt length next to the number.

## Build steps (about 55 hours)

Do steps 1–5 on CPU with a stand-in GPU service. Use the Studio T4 for in-cluster inference and timing.

1. **Cluster.** Create a k3d cluster with one server and one agent. Install Prometheus, Grafana, KEDA and Argo CD.
2. **Repo.** Keep manifests in `berth/deploy` with a base and two overlays, `local` and `gpu`. Argo CD watches the repo and applies every change.
3. **Stop Argo CD fighting KEDA.** Leave `replicas` out of the vLLM manifest and tell Argo CD to ignore that field. Otherwise it resets KEDA’s scaling.
4. **CPU backend.** Try Qwen3-1.7B on vLLM and its 4-bit GGUF on llama.cpp. Keep the same-model fallback only if CPU p95 TTFT is strictly below 2 s at 256 prompt tokens. Measure at the declared fallback concurrency and CPU allocation. Otherwise test Qwen3-0.6B (4-bit GGUF), name it in the release and publish its latency and quality. Keep one CPU replica warm while the cluster runs.
5. **Wake path.** Use a stand-in GPU pod that sleeps 90 seconds before it is ready. Prove the switch works in both directions.
6. **One-command recovery.** Implement `make studio-up` to select the CPU or T4 overlay from the current machine, create or reconcile k3d using the pinned custom k3s-gpu image on T4, install the NVIDIA device plugin on GPU nodes, apply the pinned platform manifests and restore model cache mounts. Wait for controller and CPU readiness. On T4 require one allocatable GPU, run the `nvidia-smi` smoke pod, release its GPU and check the vLLM wake path. Store manifests and benchmark data outside the disposable cluster. Exercise the command after switches in both directions with no manual `kubectl` repair.
7. **vLLM.** Request `nvidia.com/gpu: 1` in the vLLM Deployment inside Studio k3d. Pin the serving image. Set `--dtype float16`, because T4s lack native bfloat16. Set the maximum context, GPU memory share and a stable model name.
8. **Cut the cold start.** Measure each phase first: scheduling, image pull, weight load, engine start, warm-up. Then keep the image and weights on the node’s disk and compare.
9. **Failure tests.** Kill the GPU pod under load, fail the weight load, and block KEDA. Users should keep getting answers from CPU each time.
10. **End the GPU session.** Export results, record running T4-hours and switch the Studio back to CPU. Use `make studio-up` after the switch. Include idle and cold-start time in session cost.

**Done when:**

- [ ] A Git commit changes the running model settings with no manual command
- [ ] A cold request gets its first token from CPU while the GPU wakes
- [ ] Across 20 cold-to-warm-to-cold cycles, admitted requests finish on their original backend. Report overload refusals and queueing separately.
- [ ] A Grafana dashboard shows replicas, backend used and first-token time on one screen

## Benchmarks and cost

Run four tests, all with the same prompt set and output length.

1. **Cold start.** From a running T4 Studio with the GPU pod at zero, run 20 cold starts with the fallback off. Report the median and the worst, split by phase.
2. **First token while cold.** Hold the GPU pod at zero for a sustained CPU-only TTFT test. During the 20 real wake cycles report observed transition latencies separately (median and worst if sparse). Repeat at 1, 2 and 4 concurrent requests.
3. **vLLM throughput.** Use vLLM’s own serving benchmark at 1, 4, 8, 16, 32 and 64 concurrent requests. Report output tokens per second, plus p99 for first token and full request.
4. **Answer quality.** Send 200 fixed prompts to both backends. Report accuracy on a small public test, so nobody assumes the fallback is free.

Cost per million output tokens:

```latex
P = \frac{\mathrm{machine\ price\ per\ hour}}{\mathrm{tokens\ per\ second} \times 3600 \times \mathrm{utilisation}} \times 10^{6}
```

Use measured sustained output throughput for the denominator and the active fraction of billed Studio time for utilisation. Report credits/M output tokens if only a credit rate is available. Convert to dollars only with a documented dollar price. As an illustration, a $0.60 an hour machine at 1,000 tokens a second and full load costs $0.17 per million. At 10% load it costs $1.67. Report both, since utilisation decides the result.

Expect hosted APIs to be cheaper for a small model. That is still a good finding: it shows where self-hosting starts to pay. A very small model may have no hosted price, so check that before you pick it. Count input and output tokens the same way on both sides.

## Placeholders to fill

| Placeholder | What to measure | Fallback if it disappoints |
| --- | --- | --- |
| F ms | CPU fallback TTFT at stated concurrency and prompt length while the GPU pod is at zero | Use p95 or median and worst when sample counts do not support p99 |
| S s | Median of 20 cold starts, weights cached or not, stated | None needed; a long cold start helps the story |
| Model names | Exact names and quantization | None needed |
| Scaling trigger | “In-flight requests” with the push scaler, or “request rate” | Use what you built |
| T, L, N | Best throughput with p99 under a limit you set first | Report a lower concurrency |
| $P and $H | Full machine price at stated load, same model hosted, same day | Drop $H if no host offers the model |

Use “GPU pod scaled to zero.” State the CPU fallback model, GGUF quantization, prompt length and concurrency beside its TTFT. Claim Git delivery after a commit changes the running configuration. Studio switching stays a session operation.

## Interview questions to rehearse

- What is in a cold start, and which part did you cut the most?
- Why can KEDA not use vLLM’s own metrics to wake it?
- What does the user notice when the answer comes from the quantized model?
- Why not move a running answer from CPU to GPU?
- How does this compare with vLLM sleep mode or Knative?
- At what traffic level does self-hosting beat a hosted API?
- Which periods count toward billed T4-hours, and how do you recover the cluster after returning to CPU?
- How does continuous batching change the throughput and latency trade-off?

# Ferro: fault-tolerant distributed job scheduler

## Implementation from scratch · v5 · 110 hours

| Work | Hours | Exit condition |
| --- | ---: | --- |
| Contracts, submission and worker APIs | 15 | gRPC submit/pull/heartbeat/complete. Duplicate submissions with the same tenant key resolve to one job ID. |
| Persistent three-node Raft scheduler | 30 | Queue, leases, delayed jobs and cron survive election, snapshot and restore. Workers pull from the leader. |
| PostgreSQL fences and terminal reconciliation | 25 | Dispatch, completion, cancellation and dead-letter transitions obey the predicates below. Recovery covers both sides of a crash. |
| Deterministic races and recovery tests | 15 | Required stale-worker interleavings and leader crash windows pass. |
| Load, failover, checker and reporting | 25 | Stable throughput, due-to-dispatch latency, 50 leader kills, soak and reconciled outcomes. |

### State ownership and dispatch

Raft owns the queue, schedules, attempts and heartbeat leases. Assign each committed assignment a strictly increasing per-job version, for example its Raft log index. PostgreSQL owns the fence and the durable terminal outcome. Create the job row idempotently with an initial version before the first assignment. Store the tenant and idempotency key in the same Raft log entry as the submission, so a crash can never separate the key from the job. A retried submission with the same key returns the original job ID. Acknowledge only after that entry commits. Use a unique schedule ID and scheduled occurrence time for cron retries.

1. Commit the assignment in Raft before touching its PostgreSQL fence. The leader waits for the fenced update to commit before handing out work.
2. If the update affects zero rows, **do not dispatch**. Read PostgreSQL and reconcile the version and terminal outcome into Raft. If the PostgreSQL acknowledgement was lost after commit, a retry at the same version also affects zero rows. Let the unresolved lease expire and commit a fresh, higher assignment before a new dispatch.
3. A worker commits the result with its assigned version. A zero-row update rejects the write. On a lost completion acknowledgement, return the recorded outcome for an identical completed attempt. Reconcile terminal state into Raft idempotently.

```sql
-- Dispatch, parameters: new committed assignment version, job ID
UPDATE jobs SET version = $1, status = 'running'
 WHERE id = $2 AND version < $1
   AND status NOT IN ('done', 'dead-lettered', 'cancelled');

-- Completion, parameters: result, job ID, worker version
UPDATE jobs SET status = 'done', result = $1, finished_at = now()
 WHERE id = $2 AND version = $3
   AND status NOT IN ('done', 'dead-lettered', 'cancelled');
```

Declare status and version non-null. Dead-letter and cancel each allocate a higher committed version and atomically bump the PostgreSQL fence **and** set the terminal status, conditional on an older version and a nonterminal row. Acknowledge the terminal transition only after that transaction commits. If completion wins first, preserve it and reconcile Raft. Never reopen a terminal row on redelivery. Explicit replay of a dead-letter job creates a new job ID linked to the original.

### Deterministic tests

- Pause worker A immediately before its result write. Expire its lease, commit B’s higher version in PostgreSQL, dispatch to B, then resume A. A must update zero rows even if B has yet to finish.
- Pause A on its last allowed attempt. Expire the lease, commit the dead-letter state and version bump, then resume A. A must update zero rows. Repeat with cancellation.
- Kill the leader between Raft commit and the PostgreSQL bump, and again between the bump and dispatch. Verify recovery on both paths, including the equal-version zero-row case. Partition an old leader with a delayed reply and verify its stale result cannot overwrite the newer fence.
- Retry a timed-out submission, elect a leader over a cron tick, restore a snapshot and restart PostgreSQL. On promotion allow a conservative lease timeout before reassigning if old and new leader clocks differ.

Dispatch is at least once. A fenced result can commit once. A worker may still send an email twice if the external service cannot deduplicate the effect.

## Load, soak and fault tests

### Peak throughput and latency

1. Use jobs that do no work, so you measure the scheduler.
2. Raise the submission rate in steps until the backlog keeps growing. The highest stable rate is Q.
3. Dispatch latency runs from the moment a job is due to the moment a worker receives it. Measure P at 70% of peak.
4. Record whether the Raft log syncs to disk on each write. Turning that off gives a fast number that breaks the durability claim.
5. If disk sync limits throughput, try batching Raft entries. If several assignments share a log index, ensure successive assignments for the same job still have distinct increasing versions.

### Leader recovery

Kill the leader 50 times under load. Measure from the kill to the first job dispatched by the new leader. Report the median and the worst. With the Raft library’s default timeouts, a few seconds is normal.

### Soak with faults

1. The client writes every accepted job id to its own file.
2. Run at 70% of peak for eight hours, with a mix of immediate, delayed and cron jobs.
3. Every 30 to 120 seconds, pick a random fault from the table.
4. Stop submissions, let the queue drain, then run the checker.

| Fault | How | What it proves |
| --- | --- | --- |
| Kill a worker | `kill -9` | Leases expire and jobs are re-sent |
| Pause a worker past its lease | `SIGSTOP`, then `SIGCONT` | Fencing rejects the stale result |
| Kill the leader | `kill -9` | Election and recovery |
| Cut off the leader | Block its network with `iptables` | The old leader stops dispatching |
| Restart PostgreSQL | Container restart | Result writes retry safely |

**The checker passes when:**

- [ ] Every acknowledged ID has exactly one terminal outcome: done, dead-lettered or cancelled. Count committed transitions using an independent append-only observation of result commits; inspecting only the final row can hide an overwrite.
- [ ] Persist submitted IDs and acknowledgements separately. Resolve ambiguous acknowledgements by idempotency key and account separately for generated cron IDs before flagging orphan results.
- [ ] Every cron tick produced exactly one job
- [ ] Fencing rejected at least one stale write, or the test never exercised it

Also report how many jobs ran more than once. It shows you understand the guarantee.

Only kill one Raft node at a time. Three nodes survive one failure, not two. If all three run on one laptop, say so in the README.

## Placeholders to fill

| Placeholder | What to measure | Fallback if it disappoints |
| --- | --- | --- |
| K jobs | Jobs accepted in the eight-hour soak | A shorter run with the true count |
| R% | Soak rate divided by Q | 50% is acceptable; state it |
| Q jobs/sec | Highest rate with a stable backlog, disk sync on | Batch Raft entries and measure again |
| P ms | p99 dispatch latency at the soak rate, no faults | Quote it at a lower stated rate |
| L s | Median of 50 leader kills | Give the range |
| Zero lost, zero duplicates | Checker output | Find the bug first. Never round this down |

Suggested tighter opening bullet:

> Lost zero jobs and committed zero duplicate results across K jobs in an 8-hour soak at R% of peak, through F injected faults including leader kills and paused workers.

The fault count and the paused workers make the claim stronger than “nodes killed mid-run”.

## Interview questions to rehearse

- Why use Raft at all when PostgreSQL could hold the queue with `SKIP LOCKED`?
- PostgreSQL is a single point of failure. What did Raft buy you?
- Why is exactly-once execution impossible, and what do you offer instead?
- Walk through a worker that pauses for a minute and then writes its result.
- What stops an old leader from dispatching after it is cut off?
- What limits your throughput: disk sync, the network or PostgreSQL?
- How would you scale past one Raft group?
- What happens when PostgreSQL commits a version bump and the leader never receives the acknowledgement?
