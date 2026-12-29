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
- HTTP client is aiohttp: 0.18 ms CPU per request against 3.8 for httpx (`docs/verification/stage3-http-stack.txt`).
- HTTP server is uvicorn with uvloop and httptools: 0.59 ms CPU per request against 0.75 for Granian, same file. The rounds overlap, so this is a lean, not a proof; one line in `cli.py` changes it.
- The breaker opens at the tenth failure in the last 20 calls without waiting for the window to fill: ten failures are already half of twenty.
- Unknown request fields get a 400, because dropping them silently would mislead the caller.
- An `api_key` table was added to PLAN.md's list; the key check needs somewhere to look.
- PostgreSQL MCP server is DBHub 2.3.0: `postgres-mcp` 0.3.0 cannot be installed any more (it pins a package version that is gone) and 0.4.0 was hours old. The remote server is Microsoft Learn's, which needs no account.
- Third-party versions are at least a few days old when pinned, and installed without their install scripts.
- The audit head is published by a separate command, not by the gateway, so the signing key is not in the process that takes requests.
- Tokens, not Host headers, protect the MCP endpoint: DNS rebinding needs credentials the browser adds by itself. Browser origins are still refused unless listed.
- Rate-limited calls (429) and bad tokens (401) are not written to the audit chain: anyone could fill it with them.
- An old server that does not say how long its tool list is valid gets 60 seconds, private to each user.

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
- **Choice:** (b). The opt-in Rust-first gateway (`LITELLM_RUST_FIRST`) is excluded; it is off by default and is not the "Python proxy" the résumé line names. LiteLLM's default router core is itself partly Rust and stays active.
- **Rule, fixed before the sweep:** the variant with the highest valid rate wins; ties go to the lowest added p99 at that rate. Every variant runs the same key check, usage log and trace sampling.
- **Trade-off:** excluding a possibly faster shipped option. Every report must say the Rust-first gateway was excluded.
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

## D6. A laptop whose speed changes under us
- **Context:** the stage 2 verifier found that Windows load and battery power are invisible to WSL's `/proc/stat`. The variant sweep ran on battery. Fixed CPU work inside WSL ran at 30.9 to 45.2 (million steps/s) over one minute with WSL over 99.5% idle.
- **How it was found:** the verifier queried Windows performance counters and the power log through PowerShell. AUTOPILOT.md puts everything under `/mnt/c` out of bounds, so that route is not used again. `bench/canary.py` and WSL's own `/sys/class/power_supply` replace it.
- **Options:** (a) record machine speed only; (b) also wait for mains power and normal speed before starting; (c) also exclude and repeat finished runs with a low reading.
- **Choice:** (b). Constants, fixed before any run uses them: reference 39.7, start at 80% of it (31.8) or better, wait at most 600 s, then start anyway and record `started_unready`. If WSL cannot tell about mains power, go ahead and record that. No finished run is excluded.
- **Reviewer:** picked (b); (c) is unfair because each system leaves the machine at a different temperature. Against it: a slow spell in mid-run still counts as that system's failure, so readings are published next to every failure and the cause is called unknown.
- **Undo:** remove `wait_until_ready` from `bench/run.py`.

## D7. Classic or Granian LiteLLM (changes D3's last step)
- **Context:** D3 picked Granian on one 45 s run each. The verifier could not reproduce the difference (319 ms classic, 592 ms Granian). It is within noise.
- **Options:** (a) call it a tie, use classic; (b) three short interleaved rounds; (c) run both through the full protocol.
- **Choice:** (c), and compare Breakwater with the better one by D3's rule: highest valid rate, then lowest added p99. Both are published.
- **Trade-off:** about 40 minutes more per rate, and LiteLLM gets two chances to look good.
- **Reviewer:** picked (c); a 45 s run's p99 rests on about 18 requests.

## D8. What may be claimed (closes gaps in D5)
- The headline is the comparison at the highest rate where both systems are 5/5, with the failure counts at 50 rps next to it. If a rerun at 50 rps is 5/5, both results are reported: 3/5, then 5/5.
- If 25 rps is not 5/5 for LiteLLM either, there is no comparative claim from this laptop, only Breakwater's own numbers.
- At 25 rps for 600 s there are 12,000 regular requests but 3,000 streams, so TTFT is still reported at p95.
- "Not sustained on this machine" is the wording; never "LiteLLM cannot do 50 rps".
- The verifier's checks for a misconfiguration found none: tracing off, garbage collector settings and features off did not change CPU cost per request beyond noise, and the profile has no single hotspot. LiteLLM's own page also shows its pod serving 200 rps without failures at 651 ms p99 overhead, on faster cores.

## D9. Owner's changes to stage 4 (2026-12-25). These override D1, D5 and D8 where they differ
- Stages 5 and 6 come before stage 4, which the owner will start.
- The gateway under test gets 3 physical cores instead of 2 (overrides D1). The other roles must be placed again and recorded.
- LiteLLM's failure at 50 req/s is diagnosed before any comparison run.
- If LiteLLM is still unstable, no comparison is published at all (stricter than D8).

## D10. Callers who give up on a hanging provider
- **Context:** the stage 3 verifier had 120 of 120 requests fail against a hanging provider with a healthy one beside it, because its callers gave up after 2 s and a cancelled call said nothing about health.
- **Options:** (a) count a cancel after a long wait as a breaker failure (the verifier's first suggestion); (b) feed the wait into the latency score; (c) leave it and tell people to lower `first_byte_timeout`; (d) skip that provider for 30 s for the tenant that gave up, and only for that tenant.
- **Choice:** (d). (b) was built first and failed its recheck: 180 of 180 requests still timed out, because an unmeasured provider was assumed to be as slow as the hanging one, and one cancelled stream could steer every tenant away for 300 s. The test had hidden this by giving both providers a latency beforehand.
- **Trade-off:** each tenant pays for one failed request per worker and 30 s before it is moved.
- **Reviewer's view:** agreed that (a) lets one tenant hurt the others, and called (b) worse. (d) came after that review.
- **Undo:** `_note_given_up` and `_avoided` in `core/pipeline.py`.

## D11. MCP access decisions
- **Context:** PLAN.md asks for a 403 for a missing scope, but the SDK answers tool calls with HTTP 200 and an error inside.
- **Options:** (a) write the protocol layer ourselves; (b) look at the body before the SDK does, decide there, send the 403, and have the tool handler decide again on what the SDK parsed; (c) return the refusal inside a 200.
- **Choice:** (b). The handler's own decision is the protection; the look-ahead only picks the status code. A test turns the look-ahead off and checks that nothing gets through.
- **Trade-off:** two policy reads and two hash checks per call.
- **Undo:** remove the look-ahead in `mcp/proxy.py`; refusals then come back as (c).

## D12. What the audit log keeps
- **Options:** (a) full arguments and results; (b) redacted arguments, and only outcome and duration of the result; (c) hashes only.
- **Choice:** (b). A row cannot be edited later without breaking the chain, so what should not be kept must not go in. Hashes of short values can be guessed, so (c) protects less than it seems and tells an investigator nothing.
- **Trade-off:** the log cannot show what a tool returned, and redaction misses names and addresses.
- **Undo:** the event dictionaries in `mcp/proxy.py`.

D11 and D12 were not put to a reviewer before they were built. The stage 5 reviewer sees the code, not these notes.

## D13. What one caller may do to the others

From the second stage 3 review (2026-12-25). Decided by the author, put to the next reviewer with the code.

- **Rate limits.** Moving a refused request to another provider does not use the retry budget: the refusing provider did
  no work, and it is the first try at the next one. The provider is then avoided for 1, 2, 4 ... 30 seconds. Rejected:
  counting a 429 as a breaker failure, which would close off a sole provider that is only briefly over quota.
- **Long answers.** Without streaming, a long answer and a hanging provider look the same. `answer_timeout` (120 s) is
  separate from `first_byte_timeout`, and reaching it affects only that tenant's routing. The cost: a provider that hangs
  on unary requests only is found by each tenant separately.
- **Whose fault is it.** After the fourth review: 403s and answer timeouts count against a provider once three tenants met
  them with no success in between. One tenant alone cannot switch it off, and a dead key is still noticed. Before that they
  never counted, and a key answering 403 used up the retry budget (42 of 400 requests succeeded in the worst 20 s).
- **When a stream proves recovery.** Only when it has ended well. Its first chunk was enough for one version, and a
  provider whose streams died after 10 s kept winning its traffic back. If there is no other provider, a started stream
  does let requests through, or long streams would keep it closed.
- **Open requests.** 500 per tenant and worker, and unread streams end after 30 seconds. The connection pool no longer has
  a limit of its own, since waiting for a free connection looked like a slow provider.
- **An avoided provider before one that just failed.** A request goes to the provider its tenant is avoiding before it goes back to one that failed it a moment ago. The cost: if the avoided one really hangs and the other only hiccups, callers wait in vain more often (in the reviewer's simulation 30 instead of 3 of 3,000 requests, with 1% hiccups). Gain: no request fails while a healthy provider is merely being avoided.
- **Leaving a stalled stream** counts like leaving before the first byte: only that tenant avoids the provider for a while. Rejected: closing the breaker after three such tenants, as with 403s. People press "stop" on slow but healthy reasoning models, and that would switch a sole provider off.

## D14. After the stage 5 review
- **A tenant that crashes a shared server** is refused by it after 3 crashes in `restart_window`; one crash counts once per tenant with a call running, answered within the last second, or left by its caller; the server itself is tried again after the window instead of staying off for good. Rejected: one process per tenant, which multiplies memory by the number of tenants, and blocking only the one tool, since a tenant may have several that crash.
- **Where the publisher reads what is published:** from signed lines in the repository, never from the database, which is what the log is meant to protect against. The `audit_anchor` table is only a convenience. Both the publisher and `verify` read the whole Git history: lines can be removed by an ordinary commit. Every round adds a file of its own in a commit built on the newest public one, without a working copy: a shared file led to merge conflicts, and reading the history of a file that grows gets slower with its size. Lines without a good signature are ignored with a warning instead of failing, or anybody who may push could stop both with one bad line. They still can with more effort: a commit with millions of paths makes reading the history take longer than the time limit, until that commit is removed by a force-push.
- **What cannot be logged is not accepted:** NaN, numbers out of range, nesting over 100 levels, and lone surrogates get a 400 before any decision.

## D15. The injection detector
- **Horizon-Labs/prompt-injection-guard-small** (Apache-2.0, quantised ONNX, CPU). An independent audit (arXiv 2610.03448) looked for overlap between the training data of open detectors and the agent benchmarks: it found none for this family with AgentDojo, InjecAgent, tau-bench or BIPIA, while PIGuard contained InjecAgent attacks. The audit examined the larger sibling. For the small one we read its published training code and the cards of its agent-related data sets: none names AgentDojo or InjecAgent as a source. Its authors do list both among the threat models behind an evaluation set of their own.
- Rejected: Llama Prompt Guard 2 (needs an account), ProtectAI v2 (many false alarms on tool output in the same audit).
- **Threshold 0.7**, chosen on InjecAgent only: the lowest of 0.1, 0.3, 0.5, 0.6, 0.7, 0.8, 0.9 with at most 1% of 198 harmless fragments above it (1 of 198; 2 of 198 at 0.6). None of 85 whole harmless results is above 0.01. At 0.7 it flags 39% (direct harm) and 73% (data stealing) of InjecAgent's plain attacks and all of its "enhanced" ones. Those numbers tuned it, so they are not results. `eval/injection/tune.py` prints them.
- It reads overlapping windows of 512 tokens itself, since the model's own settings cut long texts off without a word.

## D16. How the guard decides
- **Provenance by text, not by data flow.** The gateway sees only calls and results, not the model's reasoning. A value is the user's if it stands in the user's message as a whole word. Rejected: tracking inside the agent (needs control of the agent) and asking a second model (can be talked around as well).
- **The application is trusted for `_meta`**, because nothing else knows what the user typed. A missing session name means tainted, not safe.
- **Ask, not refuse, is the default.** A rule that is wrong now and then is switched off if it can only say no. An approval is bound to a hash of session, user, tool and arguments and works once.
- **A trusted result does not vouch for what the model wrote** to any tool earlier in the session, also escaped or spaced differently. Otherwise it could mail an address to the user, read it back from the outbox and use it; the review before the freeze did exactly that. Only the words of the same call were left out before. A value sent in pieces and joined by the tool is still not recognised; the README says so. Over several sessions the rules must help: tools that return free text the model can write are `untrusted`.
- **Escaped text is read the strict way round.** Five reviews before the freeze each found a new spelling that fooled the comparison. So what a trusted tool said is only decoded as far as it is certain, what the model sent is read in every way we know, and whatever cannot be read fully counts against trust. A test with random names, wrappings and encodings replaces the list of examples.
- **Errors of a tool server are checked like results**, since the model reads them all the same. They never vouch for a value.
- **Results are redacted, arguments are not:** a tool needs the real values. The audit log gets redacted arguments.
- **Taint is set before the untrusted call is made**, so no failure afterwards can lose it.

## D17. Owner's decisions of 2026-12-29
- **Stage 4 layout** (fills in D9): gateway cores 2 to 4 (6 threads, still 4 workers), mock core 5, k6 and the TTFT client together on core 1, OS,
  PostgreSQL and Jaeger on core 0. It is in `bench/compose.yaml`.
- **Check that neither load generator runs short of CPU**, in `bench/run.py`. A run is invalid if either thread of core 1 is over 70% busy
  on average, if a generator's tasks waited for a CPU more than 5% of the time (the kernel's pressure figure for its container), or if the TTFT client
  started requests more than 5 ms late at p99.
  - **Not yet the owner's decision: the class "inconclusive".** The author added it after the review of 2026-12-29. A run in which our load generators were
    short of CPU counts neither as a pass nor as a failure of the system. That amends D4, where any invalid repeat means NOT SUSTAINED. All other invalid runs
    still count as failures (D4, D6). The owner has to confirm or reject it before stage 4.
  - **Its danger:** a gateway that fails may itself make the generators need more CPU. A run with every request failed and k6 short of CPU is
    called inconclusive, so a real failure could be hidden. The reasons are in the result file but not in the table.
  - **Also open:** what follows from such a run. Proposal: publish it, claim nothing at that rate, change the load generators, and start the whole comparison
    again for both systems. Never repeat only that run.
  - **Evidence that sharing should fit:** at 800 requests/s, direct to the mock, k6 used about 21% of both threads of its core and the TTFT client
    about 20% of its own (`bench/results/exploratory/20261225-153409-13d742c8-harness-ceiling.json`).
  - **Not known:** the three limits are the author's guesses. No load has run on this layout, because stage 4 has not started. Its first step
    should be a run against the mock alone, and the limits must be settled there, before either gateway is measured.
- **Failover under load** was allowed before stage 4, for success rates only: `eval/failover/PROTOCOL.md`.
- **Circuit breaker for agents:** decided after stage 4.
