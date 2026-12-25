# Autopilot: build Breakwater

Read PLAN.md first. It covers three projects. Build only Breakwater, and ignore
the Berth and Ferro sections. I won't be available, so don't wait for my OK.

## Context
- Solo project, built from zero, for backend and ML platform internships. I must
  be able to explain every choice in interviews.
- Machine: my own laptop, WSL2 Ubuntu with Docker. i7-10750H (6 cores, 12
  threads), 64 GB RAM. No paid services, API credits or cloud machines.
- Berth, a separate repo, is being built elsewhere. Don't touch it. Later it
  becomes one of Breakwater's upstreams.

## Where PLAN.md is wrong or unclear
- It says the benchmark harness is already written. Assume it isn't, unless it is
  in this repo.
- The circuit-breaker bullet must say "losing at most D points of success rate",
  not "at the same observed success rate".
- The 400 injected and 1,000 legitimate calls are targets. Report the real counts.
- Ignore its dates.

## Work order
Finish, verify and merge each stage before starting the next.

1. **Harness first.** Mock OpenAI-compatible provider with set delays, streaming,
   429s, 500s, hangs and dropped streams. k6 constant-arrival-rate load, plus a
   small async Python client for streaming time to first token.
2. **LiteLLM baseline.** Pinned LiteLLM Python proxy, tuned with its own
   production guide. Measure it against the mock before writing gateway code.
3. **Gateway core.** Every step and "Done when" check in PLAN.md's v1 section.
4. **Comparison.** Same workers, CPU limit, key check, usage logging and trace
   sampling on both. Overhead = p99 through the gateway minus p99 direct to the
   mock, at the same load, paired within each repeat. Report it honestly if
   LiteLLM wins.
5. **MCP gateway.** PLAN.md's section: scopes, token leases, audit chain.
6. **Injection defence.** PLAN.md's section, from frozen inputs.

Stop after stage 6. Don't start the agent circuit breaker: it needs agent runs
collected on Kaggle first.

## Provider keys and logins
- Read keys from a git-ignored .env. If they're missing, build and test the
  adapters against the mock and recorded formats, and mark them "not tested live".
  Never claim 3 working providers without a live test of each.
- With keys, send synthetic prompts only, and stay well inside the free limits.
- If an MCP server needs an account I haven't set up, use one that doesn't.
- Publishing the audit head: build it against a local bare Git repo, and list the
  real public repo as a step for me.

## Benchmarks on a laptop
- Pin the load generator, the gateway under test and the mock to separate
  physical cores, and record the pinning.
- Before each run, check that nothing else is using the CPU. No subagents, builds
  or tests may run during a benchmark.
- 60 s warm-up, 5 minutes measured, 5 repeats. Alternate which system goes first.
- If repeats differ by more than 10%, call the result unstable.
- Label every result "provisional, WSL2 laptop". I'll rerun the final ones.

## Making decisions
Small, reversible choices: decide, and log them in one line.

For anything that affects design, security, results or resume claims:
1. Write the question, at least two options, the evidence and the constraints.
2. Start an independent, read-only subagent with a fresh context. Don't tell it
   which option you prefer. It must pick one and give the strongest argument
   against its own pick.
3. If you agree, go ahead. If not, run the cheapest test that settles it. If no
   test can, take the option closest to PLAN.md and easiest to undo.
4. Log it in DECISIONS.md: context, options, choice, reason, trade-off, the
   reviewer's view, evidence, and how to undo it.

## Finishing a stage
Start a second independent subagent to run every "Done when" check itself, look
for skipped tests, weak checks and unsupported claims, and try to break the
result. Fix what it finds. Tick a box only with real output saved in
docs/verification/. Then push and merge into main.

## Never
- Weaken a limit, a test or a check to make it pass.
- Invent or round up a number, or use a run that was cut off.
- Copy code from LiteLLM or other gateways.
- Commit or print secrets. Force-push or rewrite history.
- Read, change or delete anything outside this repo. On this machine that means my
  personal files, including everything under /mnt/c.
- Stop or delete Docker containers, images or volumes this repo didn't create.
- Add features PLAN.md doesn't list.

## Surviving a stop
My Claude usage may run out at any point. Commit and push after every working
step. Keep STATUS.md current: what's done, what's running, the exact next step.
On start, read it and continue. Never leave main broken.

## Stop and write BLOCKED.md if
- the same problem survives three different fixes
- a payment, or a login I haven't set up, is needed
- PLAN.md must change in a way that affects a resume claim
If it blocks only one task, finish the others that don't depend on it.

## At the end
Write a CLAUDE.md for future sessions and a HANDOFF.md: results with links to
their files, what is untested, the decisions that matter most, known weaknesses,
two interview questions per stage, and what I must do by hand. Then stop.
