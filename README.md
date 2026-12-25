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
- A 429 is not a failure. That provider is skipped until its `Retry-After` has passed.

## Limitations

- Breakers, latency averages and retry budgets live in each worker process. Four workers each learn about an outage.
- Usage rows are written once a second; a killed process loses up to a second of them.
- A revoked API key works for up to 60 seconds more, because key checks are cached.
- Request fields outside the supported set (for example `logprobs`, `n`, `logit_bias`) are refused with a 400.
- Prices in `breakwater.example.toml` were read by hand on 2026-12-25 and will go stale.

## Development

```bash
./scripts/bootstrap.sh && source env.sh
make check          # lint, types, tests (starts PostgreSQL, Redis and Jaeger in Docker)
make proto          # regenerate the gRPC code
scripts/mutate.sh < tests/mutations-gateway.txt   # break the code on purpose, expect tests to fail
```
