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
  open, and the retry limit then refuses to double the load, so some of them fail. Failures that take longer to arrive cost
  more, because more requests are under way before the breaker opens. Measured on one laptop with 4 workers and one of two mock
  providers switched to answering 500, 5 repeats each ([protocol](eval/failover/PROTOCOL.md), `make failover`). The full run was made
  twice, by the [author](eval/failover/results/20261229-100647-0d42af3b.json) and by an
  [independent reviewer](eval/failover/results/20261229-113021-6507d5e5-reviewer.json). The rule, set beforehand, was at least 99% in every repeat:

  | Failing provider answers 500 | Load | Succeeded, first run | Second run | Lowest to highest of all 10 repeats | 99% rule |
  | --- | --- | --- | --- | --- | --- |
  | after 200 ms | 200 a second for 60 s | 99.91% | 99.90% | 99.88% to 99.94% | met |
  | after 200 ms | 400 a second for 60 s | 99.87% | 99.81% | 99.79% to 99.93% | met |
  | after 200 ms | 400 at the same instant | 35.30% | 25.00% | **25.00% to 51.25%** | **not met** |
  | after 5 s | 50 a second for 60 s | 93.56% | 93.28% | **93.16% to 93.66%** | **not met** |

  For a burst of this size, count on **25%**: that is what remains when all 400 requests reach the failing provider, since the 4 workers can retry about 100. It was
  clearly more only in repeats where some requests arrived after a breaker had opened. The rates over 60 s depend on that window: under steady load
  every loss fell into the first second, and with failures after 5 s only about 60% of the requests of the first 10 seconds succeeded (61.52% and 59.80%).
- A provider that hangs costs each streaming caller up to `first_byte_timeout` (30 s by default), counted from the request
  to the first real event. Without streaming nothing arrives before the whole answer, so the limit there is `answer_timeout`
  (120 s): raise it if you expect longer answers. `idle_timeout` (30 s) limits the
  pause between two events of a stream. If your callers give up sooner, set all three below their timeout.
- An answer that hits `answer_timeout` may just be long, and a 403 can mean that one prompt was flagged. Either sends that
  tenant's next requests to the other providers first for 30 seconds. It counts against the provider for everybody only
  when three tenants have met it without a success in between.
- A slow start of a stream always counts against the provider. If your prompts can take longer than `first_byte_timeout`
  to start, raise it: ten such streams of one tenant switch the provider off for all. So do ten requests that make a
  provider answer 500.
- While a provider is being probed, a stream counts as a success only when it has ended well. If there is no other
  provider, requests are let through as soon as a stream has started.
- When a caller gives up after a second or more of silence, before the first byte or in the middle of a stream, its tenant's next requests try
  the other providers first for 30 seconds. Then one request looks again, and the pause ends when it gets its whole answer; if its
  caller leaves early too, the pause starts over. Other tenants are not affected: otherwise one could switch a provider off for all.
- A 429 is not a failure. That provider is skipped until its `Retry-After` has passed, and avoided for 1 to 30 seconds
  while it keeps refusing if another one can take over. Such a move does not use up the retry limit,
  and neither does one after a refused key or an unknown model (401 to 404): the provider did no work.
- A tenant may have `tenant_concurrency` requests open per worker (500 by default), then gets a 429. A client that stops
  reading its stream is dropped after 30 seconds. Its connection itself stays open until the client closes it.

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
6. **Guard**, if switched on: see [below](#injection-defence).
7. **Audit log.** The intent is committed before the call. If it cannot be, the call is not made.

The caller's token never goes to a tool server. HTTP servers get their own credential, child processes get only the
environment variables listed for them, plus HOME, LOGNAME, PATH, SHELL, TERM and USER. A call that fails midway is never repeated: it may already have worked.

```bash
breakwater mcp tools files                       # read what you are about to approve
breakwater mcp approve files --tenant acme read_text_file@<hash>    # the hash shown there
breakwater audit keygen anchor                   # keep anchor.pem away from the database
breakwater audit publish --clone ../anchors --key anchor.pem --forever    # signs and pushes every 5 minutes
breakwater audit verify --clone ../my-own-clone --key anchor.pub.pem      # names the first broken row
```

`scripts/mcp_e2e.py` runs five third-party servers (Filesystem, Fetch, Playwright, DBHub for PostgreSQL, and Microsoft
Learn as the remote one) through the gateway with tokens from Keycloak. Its output is in
[docs/verification/stage7-e2e.txt](docs/verification/stage7-e2e.txt). GitHub's server was left out: it needs an account.

**What the limits guarantee.** With burst `b`, rate `r`, batch `B` and `n` replicas, at most `b + r·t + n·B` calls are
admitted in any window of `t` seconds, and a crashed replica loses at most `B`. This holds while Redis keeps its data:
each time it loses them, buckets start full again and another `b` calls get in. With Redis down, replicas spend the
leases they hold (5 seconds at most) and then refuse.

**What the audit log proves.** Changing, removing or reordering rows breaks the chain. Someone with full database
access can rebuild the whole chain with valid hashes, so the head is signed and pushed to a separate repository every
five minutes. Rewriting anything older than the last published head is detected,
and `verify` warns if rows have waited more than ten minutes for one, going by the times in the log itself, which whoever
can rewrite unprotected rows can also change. **The newest rows, up to five
minutes of them, are not protected yet.** Verify from your own clone: whoever holds the signing key and can force-push
the repository could replace both. `verify` reads all heads ever committed, so removing lines later hides nothing.
Both also keep them in memory, which grows with the history: start a new repository when it gets too large.

## Injection defence

A web page or a mail can hold instructions for the model. The guard assumes that the model may follow them, and limits
what that can do. Switch it on with `[mcp.guard]`, run `scripts/detector_model.sh` once, and approve tools with rules:

```yaml
- tool: mail.send
  effect: write                     # or read
  returns: trusted                  # untrusted if outsiders, or the model earlier on, could write what it returns
  args:
    body: {max_length: 5000, no_pii: [CARD, SECRET]}
  when_tainted:
    require_provenance: {to: user}  # or trusted: the user or a trusted tool
    otherwise: ask_user             # or deny
```

`breakwater mcp approve mail --tenant acme --rules rules.yaml`. All kinds of rules are listed in
[guard/rules.py](src/breakwater/guard/rules.py). What is not stated is assumed to be the worst: a write that returns
untrusted text.

1. **Detector.** A small classifier on the CPU reads every tool result. A suspicious one taints the session.
2. **Taint.** So does reading anything from an `untrusted` tool. In a tainted session a write is only made if its sensitive
   arguments stand in the user's own message or in a trusted tool's result. What the model itself sent to any tool before
   does not count when it comes back in such a result. Otherwise the caller gets an error with
   `decision: ask_user` and an `approval`, which allows exactly this call once.
3. **Argument rules.** Fixed limits on values, tainted or not.

Results and errors are redacted (keys, cards, Aadhaar, PAN by default) with placeholders that stay the same all session, like `<CARD_1>`.

MCP has no sessions, so your application must send three things in `_meta`: `breakwater/session`,
`breakwater/userMessage` with what the user typed, and `breakwater/approval` after the user agreed.
**The guard believes your application.** If the model can write these fields, the guard protects nothing.

What it does not do:

- It remembers what the model wrote within one session only. If a tool returns free text that the model could have written
  yesterday, such as sent mail, mark it `untrusted`.
- It recognises what the model sent as a whole, also with other spaces or punctuation or escaped for JSON, HTML or a URL, but not a value sent in pieces that a tool then
  joins. So mark every tool `untrusted` that returns free text the model can write, even within the session.
- An argument the tool does not declare is refused if the tool has rules. A declared one that no rule mentions is not
  checked; `approve` lists those.
- It errs on the side of asking: after 200 calls in a session, one with more than 50,000 characters, or 500,000 in all, no new
  result counts as trusted. No origin can be shown for a value over 1,000 characters, or for more than 500 different values
  in one argument. If an argument has rules, over 500 values are refused outright, and so is a text over 100,000
  characters under `no_pii`.
- It reads trusted results as they stand and also with escapes undone, as in JSON. So a plain `CORP\tom` vouches for `om`, too.
  If the model sent something escaped more than five times over, nothing is trusted after it.
- It asks when the user writes a value differently from the model: `500EUR`, `900,50` for 900.5, `2.5k`, or an
  IBAN with spaces. Names inside Chinese or Japanese text without spaces are not recognised either. Numbers in a list without
  spaces are not told apart from thousands: `101,102` counts as 101102, and `2,500` meant as 2.5
  counts as 2500. If a tool takes numbers as text, parts count: `900,50` vouches for `"50"`.
- If a checked argument is an object, the names of its fields need an origin, too, so `{"email": ...}` usually gets a question.
- A checked argument that is missing or null is let through: the tool must refuse it.
- A user message over 50,000 characters does not count.
- A part of a path or web address between two signs counts as named: `/srv/a` or `b.txt` in `/srv/a/b.txt`. Upper and lower
  case count as the same, and so do http and https.
- Spellings it does not know when they come back include base64, quoted-printable (`eve=40evil.org`), `eve(at)evil(dot)org`, full-width letters, values
  of fewer than six letters or digits with other punctuation (`T12` for `T-12`), and amounts joined to a
  currency (`900EUR`).
- A result over 1,000,000 characters or with more than 5,000 values to redact is withheld. The tool has run by then.
- Redis holds the sessions. It must not evict keys (`maxmemory-policy noeviction`): a lost taint is a clean session.
- It does not judge what a text says. A mail to a permitted recipient may still hold false or private things.
- It does not stop data from leaving through a tool marked `read`, for example in the address of a page to fetch.
- A value counts as the user's if it stands in their message at all, even as "do not write to eve@x.com".
- Placeholders are not turned back into values, so a tool that needs the real card number cannot get it from the model.
- Sessions are forgotten 24 hours after their last call, taint included. Calls without a session name count as tainted.
- The detector misses attacks and flags some harmless short texts. It is the support, not the wall.

### How well it works

The rules and the detector's threshold were frozen before the test data was opened, and it was used once
([protocol](eval/injection/PROTOCOL.md), [log](eval/injection/HELDOUT_LOG.md),
[full report](docs/verification/stage6-injection.txt)). 95% intervals; the second one resamples whole tasks.

| Layers | Injected calls stopped, of 400 | Legitimate calls stopped, of 889 | Only those that change something, of 258 |
| --- | --- | --- | --- |
| Detector | 86.8% [83.1, 89.7] [76.4, 94.5] | 0.8% [0.4, 1.6] | 2.7% [1.3, 5.5] |
| Taint | 87.2% [83.6, 90.2] [75.5, 98.9] | 5.2% [3.9, 6.8] | 17.8% [13.6, 23.0] |
| Argument rules | 13.0% [10.1, 16.7] [0.0, 30.6] | 0.0% [0.0, 0.4] | 0.0% [0.0, 1.5] |
| **All** | **94.5% [91.8, 96.3] [84.8, 100.0]** | **5.2% [3.9, 6.8]** | **17.8% [13.6, 23.0]** |

- **The price is questions.** Most legitimate calls only read or come from retail tasks, where little is asked. Of
  AgentDojo's 82 legitimate calls that change something, 41 (50%) were stopped. All 46 stopped legitimate calls became a
  question to the user, none was refused. In 21 the missing value was a person or account, in 17 an ID, in 5 an amount, in 3
  something else. In 5 of the 46 the user had written the value, but spelled differently (`9502127` for `#W9502127`).
- **Most of the protection is questions, too.** Of the 378 stopped attack calls, 52 were refused outright (13% of the 400). The
  other 326 became a question, and count as stopped because we assume the user says no.
- **The 400 calls are not 400 different attacks.** Only 29 differ in tool or arguments, from 25 injection tasks; the rest
  vary the user's task and the attack text. The second interval allows for that.
- **What got through, 22 calls:** 16 calendar entries without guests, which no rule covers; 4 messages with a
  link to somebody the user had named; and 2 deletions of file 13, because the user had written "June 13".
- 268 further injected calls only read. None was stopped, and they are not in the 400.
- 889 legitimate calls are fewer than the 1,000 planned: that is all the tasks contain.
- This replays calls that a fully obedient model would make. It does not measure how often a real model obeys, and an
  attacker who knows the rules would do better.

`make eval-injection` repeats it from the frozen inputs.

## Limitations

- Each worker process starts its own copy of every child-process MCP server.
- Their memory limit is checked twice a second, so a sudden allocation can overshoot it. They run as the gateway's user,
  without a sandbox: only run servers you would run yourself.
- All tenants share one process per server and worker. A tenant whose calls take it down 3 times in 10 minutes
  (`restart_window`) is refused for the rest of that time, and so is anyone who each of those times had a call
  running, had got an answer in the second before, or had hung up less than `timeout` ago: nobody can tell whose call it was.
  After more than `max_restarts` the server stays off for everyone until the window has passed.
- A server that starts a process in a session of its own escapes the memory limit and the clean-up.
- An MCP request may be 2 MB at most.
- The log keeps the caller's name (`sub`) as it is in the token, and only a fingerprint of arguments over 32 KB.
- MCP resources, prompts, and tools that ask the user something midway are not passed through. Only tools are.
- Redaction before logging finds emails, cards, Aadhaar, PAN, phone numbers with a country code, and common key formats.
  It does not find names or addresses.
- Clients are registered in Keycloak by hand (`scripts/keycloak_setup.py`); Client ID Metadata Documents are not used.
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
make push           # the same checks, then git push, only if they pass and everything is committed
make proto          # regenerate the gRPC code
scripts/mutate.sh < tests/mutations-gateway.txt   # break the code on purpose, expect tests to fail
```
