# Failover under load: protocol

Written and pushed before the first full run. Success rates only: this test measures no latency and supports no claim about it.
The owner allowed this one run on 2026-12-29, although `STATUS.md` bans benchmarks until stage 4.

**Question.** When the preferred one of two providers starts to answer every request with a 500, how many requests still succeed?

## Set-up

- `breakwater serve` with 4 workers, API key check and usage log in PostgreSQL, tracing off, routing defaults.
  A new gateway, database and mock for every repeat.
- Two mock providers behind one model: `a` (cheaper, so preferred) and `b` (healthy throughout: 200 ms to the first
  byte, 37 chunks 15 ms apart when streaming).
- One tenant. 80% ordinary requests, 20% streams. Each prompt is different.
- The test client reuses its connections, and the kernel decides which worker gets a new one. So the workers do not get equal shares,
  and each has its own breaker and its own reserve of 25 retries. The shares are not recorded.
- Everything runs on one laptop (WSL2) without CPU pinning.
- Load is open loop: requests are sent on a fixed schedule, whatever happens to earlier ones.
- `a` works for 10 seconds under the same load (10 requests/s before the burst). Then it is switched to failing, and counting starts with the
  next request. Requests from the warm-up are not counted, but the number of failed ones is saved.

## Scenarios, 5 repeats each

| Name | Provider `a`, once switched | Load while counting | Requests per repeat | In all |
| --- | --- | --- | --- | --- |
| `control` | keeps working | 400/s for 60 s | 24,000 | 120,000 |
| `steady-200` | 500 after 200 ms | 200/s for 60 s | 12,000 | 60,000 |
| `steady-400` | 500 after 200 ms | 400/s for 60 s | 24,000 | 120,000 |
| `burst-400` | 500 after 200 ms | 400 at the same instant | 400 | 2,000 |
| `slow-50` | 500 after 5 s | 50/s for 60 s | 3,000 | 15,000 |

The scenarios run in an order shuffled anew in every repeat, from a fixed seed. 60 s covers the first two times the breaker lets
probes through (after 30 s each).

## What counts

- **Success:** status 200 and the complete text. For a stream also `[DONE]` and no `error` event. Everything else is a
  failure, including a timeout of the test client after 60 s.
- **Success rate:** successes divided by requests planned. A request that was never sent is a failure.
- Also saved: planned, sent and successful requests for every second, failures by reason, the most requests open at once, and how
  many requests each provider received.

## Pass rule

- A scenario **passes** if the success rate is at least **99.0% in every one of its 5 repeats**. This is the threshold in `PLAN.md`.
  The rule is the same for the hard scenarios. `burst-400` and `slow-50` are expected to fail it: they show the limits.
- **Control:** at least 99.9% in every repeat. Otherwise the laptop or the test itself loses requests, and no scenario may be quoted.
- A repeat is **invalid** if the test breaks, or if any request was sent more than 1 second late. An invalid repeat
  is published and its scenario does not pass.
- Nothing is rerun because of its result. If the test has to be changed after a full run has begun, that run stays saved, and
  the reason for the change is written below.

## What will be reported

For each scenario the pooled rate, the lowest and highest repeat, and the rate over the first 10 seconds. No confidence interval: requests
in one repeat depend on each other, and five repeats are too few for one.

## Before the full run

The script was tried with `--smoke` (one repeat, a few seconds, at a tenth of the load), to see that it works. It prints a
result but saves none. It came out as expected in the table above: `burst-400` and `slow-50` lost requests at a tenth of the load, too, and the
others lost none. Scenarios and rules were written before it and not changed after it.

## Run

    make failover
    python -m eval.failover.run --report eval/failover/results/FILE.json   # the table of a saved run

Results are in `results/`, one file per run, written after every repeat.

---

# After the run (added afterwards; everything above was pushed before it, in `0d42af3`, except the `--report` line)

The first full run, 2026-12-29, [result](results/20261229-100647-0d42af3b.json). All 25 repeats were valid and nothing was rerun.

| Scenario | Succeeded | Rate | Lowest to highest repeat | First 10 s | Valid | Needed | |
| --- | --- | --- | --- | --- | --- | --- | --- |
| control | 120,000 of 120,000 | 100.00% | 100.00% to 100.00% | 100.00% | 5/5 | 99.90% | pass |
| steady-200 | 59,951 of 60,000 | 99.91% | 99.89% to 99.94% | 99.51% | 5/5 | 99.00% | pass |
| steady-400 | 119,854 of 120,000 | 99.87% | 99.80% to 99.93% | 99.27% | 5/5 | 99.00% | pass |
| burst-400 | 706 of 2,000 | 35.30% | 25.00% to 51.25% | 35.30% | 5/5 | 99.00% | **FAIL** |
| slow-50 | 14,034 of 15,000 | 93.56% | 93.50% to 93.66% | 61.52% | 5/5 | 99.00% | **FAIL** |

- The smoke test was run twice before the full run, the second time after formatting changes to the script.
- Nearly all failures are `502 upstream_error`: the retry limit refused a second try. Four requests of `slow-50` ended with a
  closed connection instead (`ServerDisconnectedError`, `ClientOSError`). They count as failures. The likely cause is a connection
  that the server closed while idle and the client reused at the same moment. This was not looked into.
- In `burst-400` about 100 requests can be retried (4 workers with a reserve of 25), so 25% is what one gets when all 400 reach the failing
  provider. In some repeats a part of them arrived after a breaker had opened.
- **Correction to the set-up above:** 60 s covers one time that the breaker lets probes through, not two. A failed probe
  closes the provider off for another 30 s, so the second comes just after the window, and later still if failures take 5 s.

## Second run, by the independent reviewer

Same script and scenarios, 2026-12-29, [result](results/20261229-113021-6507d5e5-reviewer.json). All 25 repeats were valid.
It is the reproduction that rule 2 in `CLAUDE.md` asks for, not a second try.

| Scenario | Succeeded | Rate | Lowest to highest repeat | First 10 s | Valid | Needed | |
| --- | --- | --- | --- | --- | --- | --- | --- |
| control | 120,000 of 120,000 | 100.00% | 100.00% to 100.00% | 100.00% | 5/5 | 99.90% | pass |
| steady-200 | 59,940 of 60,000 | 99.90% | 99.88% to 99.93% | 99.40% | 5/5 | 99.00% | pass |
| steady-400 | 119,782 of 120,000 | 99.81% | 99.79% to 99.83% | 98.91% | 5/5 | 99.00% | pass |
| burst-400 | 500 of 2,000 | 25.00% | 25.00% to 25.00% | 25.00% | 5/5 | 99.00% | **FAIL** |
| slow-50 | 13,993 of 15,000 | 93.28% | 93.16% to 93.40% | 59.80% | 5/5 | 99.00% | **FAIL** |

The same scenarios pass and fail. The 35.30% of the first burst did not repeat: there, some requests arrived after a breaker had opened. Why the
requests were spread out more in the first run is unknown. Two requests of `slow-50` ended with a closed connection here, too.
