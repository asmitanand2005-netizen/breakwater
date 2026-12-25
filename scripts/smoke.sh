#!/usr/bin/env bash
# Functional check of bench targets (not a measurement): scripts/smoke.sh litellm,litellm-bare
cd "$(dirname "$0")/.." && source env.sh
uv run python -m bench.run --targets "$1" --rates 50 --repeats 1 --warmup 5 --duration 15 --name smoke "${@:2}"
