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
