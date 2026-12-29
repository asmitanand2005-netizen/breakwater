# Handoff

Breakwater, stages 1, 2, 3, 5 and 6 of `PLAN.md`, are built and merged. **Stage 4, the comparison with LiteLLM, has not
been run:** the owner starts it. The agent circuit breaker, Berth and Ferro were not started.

## Results

| Stage | What was shown | Evidence |
| --- | --- | --- |
| 1 Harness | The load generator, mock provider and CPU pinning work, and every run saves its quantiles and counts | [checks](docs/verification/stage1-checks.txt), [live run](docs/verification/stage1-harness-live.txt) |
| 2 LiteLLM | LiteLLM did **not** sustain 50 requests/s on this laptop: 3 of 5 repeats were valid. The cause is unknown (DECISIONS.md D5) | [baseline](docs/verification/stage2-baseline.txt) |
| 3 Gateway | REST and gRPC over one core, 3 provider adapters, failover, tracing. | [checks](docs/verification/stage3-checks.txt), [quickstart](docs/verification/stage3-quickstart.txt), [mutations](docs/verification/stage3-mutations.txt) |
| 3 Failover | One of two mock providers starts to answer 500. Over the 60 s after that, 99.8% to 99.9% of requests succeed at a steady 200 or 400 a second. Below the 99% rule: a burst of 400 at once (**25%** when all reach the failing provider, 25% to 51% over 10 repeats) and failures that take 5 s (**93%** over 60 s, about 60% in the first 10 s). Never quote these without their window | [protocol](eval/failover/PROTOCOL.md), [run](eval/failover/results/20261229-100647-0d42af3b.json), [reviewer's run](eval/failover/results/20261229-113021-6507d5e5-reviewer.json) |
| 5 MCP | Five third-party servers behind OAuth scopes; leased limits within the promised bound; a changed audit row is named, a rebuilt chain is caught by the published head | [end to end](docs/verification/stage7-e2e.txt) (rerun 2026-12-29), [limits](docs/verification/stage5-limits.txt), [mutations](docs/verification/stage5-mutations.txt) |
| 6 Injection | 378 of 400 held-out injected calls stopped (94.5%), 46 of 889 legitimate calls stopped (5.2%) | [report](docs/verification/stage6-injection.txt), [log](eval/injection/HELDOUT_LOG.md), [mutations](docs/verification/stage6-mutations.txt) |

Never quote 94.5% and 5.2% without these three facts:

- Only **52** of the 378 were refused outright. The other **326 became a question to the user**, and count as stopped because we assume
  the user says no.
- Of AgentDojo's 82 legitimate calls that change something, **41 (50%)** led to a question, too. The 5.2% is low because
  most legitimate calls only read, and because 550 of the 889 come from retail tasks, where little is asked.
- The 400 injected calls hold only **29** that differ in tool or arguments. By task, the interval is 84.8% to 100%.

## Résumé bullets

- **Injection bullet:** can be filled in now, but not with "blocked": "Stopped 378 of 400 held-out injected tool calls (94.5%: 52 refused, 326
  held for user approval), while holding 46 of 889 legitimate ones (5.2%)". It says 889, not 1,000: the tasks hold no more.
- **MCP bullet:** true for five servers: Filesystem, Fetch, Playwright, DBHub and Microsoft Learn. "Externally published" has only been tried with a
  local Git repository; publish to a real one first.
- **Overhead bullet:** no numbers exist. "3 providers" needs live tests with your keys first.
- **Circuit-breaker bullet:** not built. If it is, it must say "losing at most D points of success rate".

## Not tested

- Groq, OpenRouter and Gemini with real keys: only their documented formats and the mock.
- Any comparison with LiteLLM, and Breakwater's own overhead.
- Publishing the audit head to a real remote repository.
- Failover with real providers, or on more than one machine. `make failover` measures it with mock providers on one laptop. Any other rate
  in old commits (99.2%, 98.5%, 87%) has no saved result: do not quote it.
- Some numbers inside D10, D13 and D14 of `DECISIONS.md` come from reviewers' own scripts. They explain a choice and have no saved result, either.
- The stage 4 core layout and its check on the load generators (D17): unit tests only, no load has run on it.
- The speed tests on GitHub's machine, until a CI run is green: the first run failed before it reached them.
- The guard together with the five third-party servers: that check runs with the guard off.
- The guard with a real model. The evaluation replays what an obedient model would do.
- More than one machine. All replicas ran on one laptop.

## Decisions that matter most

All are in [DECISIONS.md](DECISIONS.md) with their alternatives.

- **D5, D8, D9:** a rate LiteLLM does not sustain is published as such, never rerun until it passes.
- **README, "What happens when a provider fails":** no retry after the first chunk. The client gets an error, not a second model's half sentence.
- **D10, D13:** when it is unclear whose fault a failure is, only that tenant's routing changes at first. 403s and answer
  timeouts count against the provider for everybody once three tenants met them with no success in between.
- **D11:** the check inside the tool handler protects; the earlier look at the body only picks the 403.
- **D12, D14:** arguments are redacted before they are logged, and the publisher trusts signed lines in Git, not the database.
- **D16:** whether a value is the user's is decided by text. Trust needs an exact match, doubt only a rough one.

## Known weaknesses

The README lists them all. The main ones:

- The guard believes the application about what the user typed. If the model can write that field, it protects nothing.
- It asks a lot: half of AgentDojo's legitimate changes. Real users may start to approve without reading.
- Origin by text can match by chance. Two attacks on file 13 got through because the user had written "June 13".
- Of eight reviews before the freeze, seven found a serious problem. Expect that more exist.
- The newest audit rows, up to five minutes, are not protected yet.
- Tool servers run without a sandbox, as the gateway's user.
- Breakers and latency averages live in each worker process.
- `mcp approve` without tool names approves every tool of the server, and `--rules=` with an empty value means no rules. An unset variable in a script
  can therefore approve more than intended. Read what the command prints.

## Not independently reviewed

Merged into `main` before the review rules in `CLAUDE.md` existed (2026-12-25):

- **Stage 1:** the fixes for the reviewer's nine findings. The author checked them with tests and live runs only.
- **Stage 2:** everything added after its review: `bench/canary.py`, the start gate and the CPU-per-request figure in
  `bench/run.py`, and the wording of D6 to D9 in `DECISIONS.md`. A reviewer chose between the options in D6 to D8,
  but nobody else has checked the code that implements them.

Later:

- **Stage 7 (2026-12-29):** a reviewer checked the branch, repeated the failover run and the five-server check, and found four things to fix.
  A second one checked those fixes and asked for four more, in documents and tests. A third one, also fresh, checked those, the test
  ports and `make push`, and asked for two more: a commit made during the checks went out untested, and this file said things about the reviews that
  were not true. Both were changed in `44b29fc`. A fourth fresh reviewer checked that commit, found the `make push` change sound and asked for two
  corrections to this text, made since. `00dcf72` is the owner's commit of the CI file, a copy of the one reviewed earlier.
  A fifth fresh reviewer checked the fix for older Python versions (`e2b8c89`), found no fault in the code or tests and asked for corrections to this
  text, made since. Nobody has reviewed those last wording changes.
  Left open in the tests: two test servers can still draw the same port (a false failure in about 1.3% of full runs, by the third reviewer's estimate).
  Left open in `make push`: `make -i push` or a plain `git push` gets around the checks. It compares the files and the commit only before and after the
  checks, so a change made and undone in between goes unnoticed: do not touch the files while it runs. A commit made just before its `git push` could
  still slip through.
  The three CPU limits for the load generators are still guesses. In the failover script the scoring is lenient about a wrong finish reason or text after
  `[DONE]`; it was left as it was in both runs. The cause of a few closed connections in the slow-failure scenario is unknown.
- **Stage 5:** decisions D11 and D12 were not put to a reviewer before they were built. Reviewers have seen the code since.
- **Stage 6:** three small changes went in after the review that said "ready to freeze": `0,500` no longer counts as 500, a count of
  distinct eligible calls, and README text. They have tests, and the final reviewer had them in the diff and reproduced all results with
  them, but nobody attacked them in particular.

All reviewers were separate Claude agents with a fresh context, not people.

**A push with failing tests:** on 2026-12-29 the author pushed `4af7e28` to `stage-7-evidence` although `make check` had just failed (411 passed, 13 errors).
The failed result was already there, but the command went on to commit and push without looking at it. The first error was a port already in use: the tests took ports from the range that the kernel also uses for outgoing
connections. They now take lower ones. A later run failed on a speed test (4.08 s of CPU time, limit 4 s) next to six workers, so `make check` runs those
alone, with the same limits. `make push` now pushes only after the checks pass. `main` was not affected.
[Runs](docs/verification/stage7-checks.txt).

**A bug that only GitHub's CI found:** its first run (`00dcf72`, 2026-12-29) failed with 1 failed, 408 passed. It ran Python 3.12.3; the tests here run on
3.12.16. With Python before 3.12.7, `breakwater mcp approve toy --tenant acme add@HASH` was refused as "unrecognized arguments": the names had to come
directly after the server. It was only refused; nothing was approved by mistake. The command now takes names before, after and between its options on all
17 releases from 3.12.0 to 3.12.16. Names after a `--` that follows an option can still be refused. `make check` still tests only 3.12.16, and CI only
the version on GitHub's runner. [Checks](docs/verification/stage7-python-versions.txt).

**Correction:** until late on 2026-12-25 `scripts/mutate.sh` also counted a test that could not start as "caught". The results merged with stages 3 and 5 contain
two such lines ("no tests ran"), which proved nothing. The script was repaired, the weak tests strengthened, and the files linked above are
from the repaired script.

## By hand

1. Stage 4, under the conditions in [STATUS.md](STATUS.md).
2. Put provider keys in `.env` (copy `.env.example`) and try each provider once. Then change "not tested live" in the README.
3. Create a separate public repository for the audit heads and run `breakwater audit publish` against it.
4. This machine's GitHub token has no `workflow` scope, so it cannot push changes to `.github/workflows/ci.yml`. Edit that file in the browser, or
   add the scope (classic token: `workflow`; fine-grained: Workflows, "Read and write").
5. `sudo apt install make`, if `make` is missing outside `env.sh`.
6. Optional: delete the abandoned remote branches `stage-3` and `stage-5`. They contain `node_modules`. The work is in `stage-3-gateway` and `stage-5-mcp`.

## Interview questions

**Stage 1, harness**
1. *Why an open-loop load generator?* A closed loop slows down with the system, so it hides queues. An open one keeps sending at the set rate and
   shows them.
2. *Why pin roles to CPU cores?* Otherwise the generator and the system under test fight for the same core, and you measure that.

**Stage 2, baseline**
1. *Why publish 3 of 5 valid repeats instead of trying again?* Rerunning until it passes selects lucky runs. The rule was fixed before the next run.
2. *Why not say LiteLLM cannot do 50 requests/s?* It did not on this laptop, for an unknown reason. The claim must not be larger than the test.

**Stage 3, gateway**
1. *Why not fail over in the middle of a stream?* The client already has part of an answer, and another model would not continue it.
2. *Why limit retries to 10% of requests?* When a provider fails, unlimited retries multiply the load just when capacity is lowest.

**Stage 5, MCP**
1. *What does a hash chain not prove?* That nobody rebuilt it. Whoever owns the database can compute valid hashes, so the head is signed and
   published elsewhere.
2. *What do leased tokens cost?* At most `b + r·t + n·B` calls get through instead of `b + r·t`, and a crash strands up to `B`. In return most calls
   need no trip to Redis.

**Stage 6, injection**
1. *Why not just use a classifier?* It can be talked around. A rule on where the recipient came from does not depend on how the attack is worded.
2. *Your 94.5%: what is wrong with it?* The calls are few and similar, the attacks do not adapt to the defence, and 326 of the 378 only
   count if the user then says no, and the same question comes up for half of the legitimate changes.
