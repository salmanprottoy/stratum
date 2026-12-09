SHELL := /bin/bash
COMPOSE := docker compose -f infra/docker-compose.yml
TEST_DB := postgres://stratum:stratum@localhost:5432/stratum?sslmode=disable
TEST_DB_POOLED := postgres://stratum:stratum@localhost:6432/stratum?sslmode=disable

.PHONY: help up down logs ps migrate seed test test-go test-py test-integration test-e2e smoke fmt vet check load clean

help:
	@echo "Stratum targets:"
	@echo "  make up               build and start the local stack"
	@echo "  make down             stop the stack and delete volumes"
	@echo "  make migrate          apply SQL migrations"
	@echo "  make seed             create the demo tenant and dev API key"
	@echo "  make test             go test -race and pytest (unit only)"
	@echo "  make test-integration go/pytest integration suites against compose"
	@echo "  make test-e2e        run the worker retry end-to-end test in Docker"
	@echo "  make smoke            upload -> INDEXED -> search -> trace on a running stack"
	@echo "  make check            vet, unit tests, contract tests"
	@echo "  make load             run the k6 spike (requires k6 and make up)"

up:
	$(COMPOSE) up -d --build
	$(COMPOSE) ps

down:
	$(COMPOSE) down -v --remove-orphans

logs:
	$(COMPOSE) logs -f api relay worker

ps:
	$(COMPOSE) ps

migrate:
	$(COMPOSE) run --rm migrate

seed:
	$(COMPOSE) run --rm seed

test: test-go test-py

test-go:
	cd services/ingest-api && go test -race ./...

test-py:
	cd services/ai-worker && uv run pytest -q

test-integration:
	$(COMPOSE) up -d postgres pgbouncer redpanda redpanda-init azurite
	$(COMPOSE) run --rm migrate
	cd services/ingest-api && TEST_DATABASE_URL="$(TEST_DB)" TEST_DATABASE_URL_PGBOUNCER="$(TEST_DB_POOLED)" \
		go test -race -tags=integration ./...
	cd services/ai-worker && TEST_DATABASE_URL="$(TEST_DB)" uv run pytest -q tests/test_repository.py
	$(COMPOSE) --profile test run --rm --build worker-test

test-e2e:
	$(COMPOSE) up -d postgres redpanda redpanda-init
	$(COMPOSE) run --rm migrate
	$(COMPOSE) --profile test run --rm --build worker-test

fmt:
	cd services/ingest-api && gofmt -w .
	cd services/ai-worker && uv run python -m compileall -q src

vet:
	cd services/ingest-api && go vet ./...

check: vet test

smoke:
	bash scripts/smoke.sh

load:
	k6 run loadtests/ingest_spike.js

clean:
	rm -rf services/ingest-api/bin services/ingest-api/coverage.out
