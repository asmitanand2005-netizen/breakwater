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

Results are in `results/`, one file per run, written after every repeat.
