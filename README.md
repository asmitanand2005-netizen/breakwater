# Breakwater

An LLM gateway in async Python. Applications speak the OpenAI chat API (REST) or the same contract over
gRPC; Breakwater picks a provider by cost and latency, fails over when one breaks, and records usage and
traces. An MCP tool gateway is being added ([STATUS.md](STATUS.md)).

```mermaid
flowchart LR
  C1[OpenAI client] -->|REST, SSE| R[rest.py]
  C2[gRPC client] --> G[grpc.py]
  R --> P[Pipeline: key check, route, retry, breaker]
  G --> P
  P --> A[Groq / OpenRouter / Gemini / any OpenAI-compatible server]
  P -.batched.-> U[(PostgreSQL usage)]
  P -.batched.-> J[Jaeger]
```

## Five-minute start

Needs Docker.

```bash
cp .env.example .env      # optional: add provider keys
docker compose --env-file .env -f deploy/compose.yaml up --build -d --wait
KEY=$(docker compose -f deploy/compose.yaml exec -T gateway python -m breakwater.cli create-key --tenant me)
curl -N localhost:8000/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"demo","stream":true,"messages":[{"role":"user","content":"hi"}]}'
```

`demo` is a fake provider. Traces are at http://localhost:16686. With the OpenAI client only `base_url` changes:

```python
OpenAI(base_url="http://localhost:8000/v1", api_key=KEY).chat.completions.create(model="demo", messages=[...])
```

## Providers

| Provider | Adapter | Tested against |
| --- | --- | --- |
| Groq | OpenAI format | documented formats and the mock, **not tested live** |
| OpenRouter | OpenAI format | documented formats and the mock, **not tested live** |
| Gemini | native `generateContent`, fully translated | documented formats and the mock, **not tested live** |

## What happens when a provider fails

- **Before the first chunk:** the request moves to another provider. At most 3 attempts, exponential backoff with
  full jitter, and retries are capped at 10% of requests plus a reserve of 25 per worker.
- **After the first chunk:** the client already holds part of an answer, and another model would not continue the
  same sentence. The stream ends with an `error` event and no `[DONE]`. **This is not hidden and not retried.**
- A provider and model that fail 10 of the last 20 calls are skipped for 30 seconds, then probed with 3 requests.
- That holds under steady load. In a sudden burst many requests reach the failing provider before its breaker can
  open, and the retry limit then refuses to double the load. Measured with one of two providers answering 500 after
  200 ms and 4 workers: 99.2% success at 200 requests a second, 98.5% at 400, and 25% for 400 requests at the same instant.
  Failures that take longer to arrive cost more: with 500s after 5 s at 50 requests a second, 90% succeeded.
- A provider that hangs costs each streaming caller up to `first_byte_timeout` (30 s by default), counted from the request
  to the first real event. Without streaming nothing arrives before the whole answer, so the limit there is `answer_timeout`
  (120 s): raise it if you expect longer answers. If your callers give up sooner, set both below their timeout.
- An answer that hits `answer_timeout` may just be long, so it does not count against the provider for everybody. Only that
  tenant's next requests try the other providers first, for 30 seconds.
- When a caller gives up after a second or more without a first byte, its tenant's next requests try
  the other providers first for 30 seconds. Other tenants are not affected: otherwise one could switch a provider off for all.
- A 403 can mean that one prompt was flagged, so it moves the request on but affects only that tenant's routing.
- A 429 is not a failure. That provider is skipped until its `Retry-After` has passed, and avoided for 1 to 30 seconds
  while it keeps refusing if another one can take over. Such a move does not use up the retry limit.
- A tenant may have `tenant_concurrency` requests open per worker (500 by default), then gets a 429. A client that stops
  reading its stream is dropped after 30 seconds.

## Limitations

- Breakers, latency averages and retry budgets live in each worker process. Four workers each learn about an outage.
- Usage rows are written once a second; a killed process loses up to a second of them. If the connection breaks just after
  PostgreSQL stored a batch but before it said so, that batch is stored twice (same `request_id`).
- A revoked API key works for up to 60 seconds more, because key checks are cached. The other way round, when PostgreSQL
  is unreachable for longer than that, model requests get a 503.
- Decoding a request blocks its worker. A 17 MB gRPC message made of a million tiny ones held up others for seconds.
- Latency is measured on streams only. A model that is never streamed is routed by cost alone. A dearer provider without
  any measurement is assumed to be as fast as the best one, so it is chosen only when the cheaper one is unavailable.
- A request that is cancelled, a reply without counts and a stream that ends early have no token counts from the provider. Their usage rows are an estimate (4 characters a token),
  marked `estimated`.
- Request fields outside the supported set (for example `logprobs`, `n`, `logit_bias`) are refused with a 400. Fields that only some
  providers have (penalties, `strict` tools, `parallel_tool_calls: false`) go to a provider that has them, or get a 400.
- Prices in `breakwater.example.toml` were read by hand on 2026-12-25 and will go stale.

## Development

```bash
./scripts/bootstrap.sh && source env.sh
make check          # lint, types, tests (starts PostgreSQL, Redis and Jaeger in Docker)
make proto          # regenerate the gRPC code
scripts/mutate.sh < tests/mutations-gateway.txt   # break the code on purpose, expect tests to fail
```
