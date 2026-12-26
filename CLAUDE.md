# Working rules for this repository

`AUTOPILOT.md` and `PLAN.md` say what to build. `STATUS.md` says where things stand.

## Review and evidence rules (owner, 2026-12-25)

1. An independent, read-only reviewer with a fresh context checks every change
   before it merges, including quick fixes made during a live session.
2. The reviewer gets the requirement, the code and the raw results, but not your
   conclusion. It must reproduce the key result and try to break it.
3. Blind comparisons: label systems or models A and B, randomise their order, and
   fix the metrics and pass rule before looking. Reveal the names only after the
   analysis is saved.
4. Held-out data is used once, after the design is frozen. Log who opened it and
   when.
5. Lint, type checks and tests must pass before every merge.
6. In HANDOFF.md, list anything that wasn't independently reviewed.

## Working here

- `./scripts/bootstrap.sh && source env.sh`, then `make check` (lint, types, tests; starts its services in Docker).
  Everything the project needs is in `.tools/`, outside Git.
- `README.md` says what it does and does not do, `DECISIONS.md` why, `HANDOFF.md` what is unproven. Update them with the code.
- After changing a check, run its list, for example `bash scripts/mutate.sh < tests/mutations-mcp.txt` (also `-gateway`, `-guard`).
  It tests the last commit, so commit first. `SURVIVED` means a test is missing, `NO MATCH` that the pattern is out of date,
  `NO TEST FAILED` that the tests did not run properly. Only `caught` is good.
- **The guard is frozen** (`src/breakwater/guard/`, `eval/injection/`). Its held-out set is used up. If you change the guard, the
  numbers in the README belong to the old version, and a new claim needs new held-out data.
- Stage 4 is the owner's to start. Its conditions are in `STATUS.md`. Quote no latency numbers before that.
- Stay inside WSL and this repository. Nothing under `/mnt/c`. Only synthetic prompts. Keys only in `.env`.
