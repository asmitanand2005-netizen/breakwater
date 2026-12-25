# Handoff

Work in progress. The full handoff is written after the last stage.

## Not independently reviewed

Merged into `main` before the review rules in `CLAUDE.md` existed (2026-12-25):

- **Stage 1:** the fixes for the reviewer's nine findings. The author checked them with tests and live runs only.
- **Stage 2:** everything added after its review: `bench/canary.py`, the start gate and the CPU-per-request figure in
  `bench/run.py`, and the wording of D6 to D9 in `DECISIONS.md`. A reviewer chose between the options in D6 to D8,
  but nobody else has checked the code that implements them.
