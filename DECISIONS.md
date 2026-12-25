# Decisions

## Small ones, one line each
- Tools (uv, make, Python 3.12) live in git-ignored `.tools/`, because sudo needs a password and nothing outside the repo may change.
- Docker sees 31 GB RAM, not 64: that is WSL2's default half. No effect on these tests.
- Mock faults are chosen by model name (stateless, multi-worker) or per provider over HTTP (tests).
- Mock timing copies LiteLLM's published shape: 200 ms, 37 content chunks, 15 ms apart.
- k6 sends the 80% regular share; the Python client sends the 20% streaming share, so TTFT gets >10,000 samples at 200 rps.
- Latency is timed from when a request was due (TTFT client), so a late client cannot hide a delay.
- Saved distribution = 103 quantiles plus count/min/max per run, not one row per request.
- Short runs go to `bench/results/exploratory/`; only 60 s + 300 s x 5 on a clean commit goes to `bench/results/`.
- No `gh` CLI on this machine, so stages merge locally with `--no-ff` instead of through pull requests.
- The GitHub token here cannot push workflow files. The CI definition is kept at `deploy/ci/github-actions.yml` until the owner moves it to `.github/workflows/ci.yml`; until then nothing runs in CI.
