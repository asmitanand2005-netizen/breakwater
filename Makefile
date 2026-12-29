SHELL := /bin/bash
UV := source ./env.sh && uv
.PHONY: push detector eval-injection failover proto services services-down setup check lint types test bench-smoke bench-direct

setup:            ## install the locked environment into the repo
	$(UV) sync

lint:
	$(UV) run ruff check && $(UV) run ruff format --check

types:
	$(UV) run mypy

proto:            ## regenerate src/breakwater/v1 and lint the contract
	$(UV) run python -m grpc_tools.protoc -I proto --python_out=src --pyi_out=src --grpc_python_out=src \
	  proto/breakwater/v1/*.proto
	docker run --rm -v $(CURDIR)/proto:/w -w /w bufbuild/buf:1.61.0 lint

services:         ## PostgreSQL, Redis and Jaeger for the tests, on 127.0.0.1 only
	docker compose -f tests/compose.yaml up -d --wait

services-down:
	docker compose -f tests/compose.yaml down -v

detector:         ## the injection classifier, 270 MB once
	@scripts/detector_model.sh

test: services detector  ## the tests with a time limit run last and alone: next to six workers they miss it
	$(UV) run pytest -q -m "not timing"
	$(UV) run pytest -q -n 0 -m timing

check: ; $(MAKE) -j3 lint types test

push: SHA := $(shell git rev-parse HEAD)
push:             ## use this, not git push: commit first, and nothing goes out unless the checks pass
	@test -z "$$(git status --porcelain)" || { echo "commit first: what is pushed must be what was tested"; exit 1; }
	$(MAKE) check
	@test -z "$$(git status --porcelain)" || { echo "the files changed during the checks: not pushed"; exit 1; }
	@test "$$(git rev-parse HEAD)" = "$(SHA)" || { echo "HEAD moved during the checks: not pushed"; exit 1; }
	git push

bench-smoke:      ## 20 s sanity run, not a result
	$(UV) run python -m bench.run --targets direct --rates 200 --repeats 1 --warmup 5 --duration 15 --name smoke

bench-direct:     ## harness floor: the full-length protocol against the mock alone
	$(UV) run python -m bench.run --targets direct --rates 200 --name direct

sweep-litellm:    ## short sweep to choose the best LiteLLM variant (rule: DECISIONS.md D3)
	$(UV) run python -m bench.run --targets litellm,litellm-granian,litellm-gateway --rates 50,100,150,200 \
	  --repeats 1 --warmup 30 --duration 45 --no-evidence --name litellm-variants

baseline-litellm: ## full protocol for the chosen variant against the mock alone, about 75 min
	$(UV) run python -m bench.run --targets direct,litellm-granian --rates 50 --name litellm-baseline

INJECTION := eval/injection
eval-injection: services detector  ## replay the frozen sessions through the gateway and print the tables
	$(UV) run python -m eval.injection.replay $(INJECTION)/held_out/sessions.jsonl.gz results/injection
	$(UV) run python -m eval.injection.report results/injection $(addprefix $(INJECTION)/held_out/,sessions.jsonl.gz agentdojo.json retail.json)

failover: services  ## success rates while a provider fails, about 30 min; rules: eval/failover/PROTOCOL.md
	$(UV) run python -m eval.failover.run
