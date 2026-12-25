# Breakwater

An LLM gateway in async Python. Applications speak the OpenAI chat API (REST) or the same contract over
gRPC; Breakwater picks a provider by cost and latency, fails over when one breaks, and records usage and
traces. Agents reach their tools through one MCP endpoint that checks every call and keeps a tamper-evident log.

```mermaid
flowchart LR
  C1[OpenAI client] -->|REST, SSE| R[rest.py]
  C2[gRPC client] --> G[grpc.py]
  R --> P[Pipeline: key check, route, retry, breaker]
  G --> P
  P --> A[Groq / OpenRouter / Gemini / any OpenAI-compatible server]
  P -.batched.-> U[(PostgreSQL usage)]
  P -.batched.-> J[Jaeger]
  C3[MCP client] -->|OAuth token| M[mcp/proxy.py: token, limit, policy, scope, tool hash]
  M --> T[MCP servers: child processes or HTTP]
  M --> L[(Audit chain)]
  M -.leases.-> X[(Redis)]
  L -.signed heads.-> O[Separate Git repository]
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
- A provider that hangs costs each caller up to `first_byte_timeout` (30 s by default). If your callers give up sooner,
  set it below their timeout. When a caller gives up after a second or more without a first byte, its tenant's next requests try
  the other providers first for 30 seconds. Other tenants are not affected: otherwise one could switch a provider off for all.
- A 429 is not a failure. That provider is skipped until its `Retry-After` has passed.

## MCP gateway

One Streamable HTTP endpoint for many servers. Tools are named `server.tool`. It speaks the 2026-07-28 spec and,
through the official SDK, the older handshake versions, on both sides.

A call goes through these checks, in this order. The first that fails ends it:

1. **Token.** Signature, issuer, expiry and audience. A token issued for another service is refused.
2. **Rate limit**, per tenant, over all replicas.
3. **Policy.** No approval for this tenant and tool means no.
4. **Scope.** Each tool has its own, such as `tool:files.read_text_file`. Missing: HTTP 403 that names it.
5. **Unchanged tool.** Approving stores a hash of the tool's whole definition. If the server later changes the
   description or schema, the tool disappears and calls are refused until someone approves it again.
6. **Audit log.** The intent is committed before the call. If it cannot be, the call is not made.

The caller's token never goes to a tool server. HTTP servers get their own credential, child processes get only the
environment variables listed for them. A call that fails midway is never repeated: it may already have worked.

```bash
breakwater mcp tools files                       # read what you are about to approve
breakwater mcp approve files --tenant acme read_text_file
breakwater audit keygen anchor                   # keep anchor.pem away from the database
breakwater audit publish --clone ../anchors --key anchor.pem --forever    # signs and pushes every 5 minutes
breakwater audit verify --clone ../my-own-clone --key anchor.pub.pem      # names the first broken row
```

`scripts/mcp_e2e.py` runs five third-party servers (Filesystem, Fetch, Playwright, DBHub for PostgreSQL, and Microsoft
Learn as the remote one) through the gateway with tokens from Keycloak. Its output is in
[docs/verification/stage5-e2e.txt](docs/verification/stage5-e2e.txt). GitHub's server was left out: it needs an account.

**What the limits guarantee.** With burst `b`, rate `r`, batch `B` and `n` replicas, at most `b + r·t + n·B` calls are
admitted in any window of `t` seconds, and a crashed replica loses at most `B`. With Redis down, replicas spend the
leases they hold (5 seconds at most) and then refuse.

**What the audit log proves.** Changing, removing or reordering rows breaks the chain. Someone with full database
access can rebuild the whole chain with valid hashes, so the head is signed and pushed to a separate repository every
five minutes. Rewriting anything older than the last published head is detected. **The newest rows, up to five
minutes of them, are not protected yet.** Verify from your own clone: whoever holds the signing key and can force-push
the repository could replace both.

## Limitations

- Each worker process starts its own copy of every child-process MCP server.
- Their memory limit is checked twice a second, so a sudden allocation can overshoot it. They run as the gateway's user,
  without a sandbox: only run servers you would run yourself.
- MCP resources, prompts, and tools that ask the user something midway are not passed through. Only tools are.
- Redaction before logging finds emails, cards, Aadhaar, PAN, phone numbers with a country code, and common key formats.
  It does not find names or addresses.
- Clients are registered in Keycloak by hand (`scripts/keycloak_setup.py`); Client ID Metadata Documents are not used.

- Breakers, latency averages and retry budgets live in each worker process. Four workers each learn about an outage.
- Usage rows are written once a second; a killed process loses up to a second of them.
- A revoked API key works for up to 60 seconds more, because key checks are cached.
- Latency is measured on streams only. A model that is never streamed is routed by cost alone.
- A stream that ends early has no token counts from the provider. Its usage row is an estimate (4 characters a token),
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
