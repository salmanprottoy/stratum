SHELL := /bin/bash
COMPOSE := docker compose -f infra/docker-compose.yml
TEST_DB := postgres://stratum:stratum@localhost:5432/stratum_test?sslmode=disable
TEST_DB_POOLED := postgres://stratum:stratum@localhost:6433/stratum_test?sslmode=disable
TEST_DB_DOCKER := postgres://stratum:stratum@postgres:5432/stratum_test?sslmode=disable
TEST_SB_CONN := Endpoint=sb://localhost;SharedAccessKeyName=RootManageSharedAccessKey;SharedAccessKey=SAS_KEY_VALUE;UseDevelopmentEmulator=true;
TEST_SB_ENV := TEST_SERVICEBUS_CONNECTION_STRING="$(TEST_SB_CONN)" TEST_SERVICEBUS_QUEUE=documents
.PHONY: help up down logs ps migrate seed test test-go test-py test-servicebus servicebus-up test-integration test-drill test-e2e smoke fmt vet check load clean dlq-list dlq-replay test-retrieval test-guardrails retrieval-eval

help:
	@echo "Stratum targets:"
	@echo "  make up               build and start the local stack"
	@echo "  make down             stop the stack and delete volumes"
	@echo "  make migrate          apply SQL migrations"
	@echo "  make seed             create the demo tenant and dev API key"
	@echo "  make test             go test -race and pytest (unit only)"
	@echo "  make test-servicebus  run the Service Bus emulator and DLQ replay tests"
	@echo "  make test-integration go/pytest integration suites against compose"
	@echo "  make test-drill      run the PostgreSQL, Blob and Terraform state backup/restore drill"
	@echo "  make test-e2e        run the retry end-to-end tests in Docker"
	@echo "  make dlq-list         list one DLQ page (LIMIT=N, AFTER=cursor, TIMEOUT=s)"
	@echo "  make dlq-replay ALL=1  replay the whole DLQ (DOCUMENT=<id>, DRY=1, AFTER=cursor, TIMEOUT=s)"
	@echo "  make smoke            upload -> INDEXED -> search -> trace on a running stack"
	@echo "  make check            vet, unit tests, contract tests, guardrail tests"
	@echo "  make test-retrieval   run the retrieval harness and gold-set tests"
	@echo "  make test-guardrails  run the CI guardrail script tests"
	@echo "  make load             run the k6 spike (requires k6 and make up)"
	@echo "  make retrieval-eval   run the retrieval harness (needs API_URL and RETRIEVAL_PROVIDER_LABEL)"

up:
	$(COMPOSE) up -d --build
	$(COMPOSE) ps

down:
	$(COMPOSE) --profile test down -v --remove-orphans

logs:
	$(COMPOSE) logs -f api relay worker sweeper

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

servicebus-up:
	$(COMPOSE) --profile test up -d servicebus-sql servicebus-emulator
	@echo "Waiting for the Service Bus emulator health endpoint..."
	@deadline=$$((SECONDS + 180)); \
	for i in $$(seq 1 90); do \
		if curl -fsS --max-time 5 http://localhost:5300/health >/dev/null 2>&1; then \
			echo "Service Bus emulator is healthy"; exit 0; \
		fi; \
		if [ "$$SECONDS" -ge "$$deadline" ]; then break; fi; \
		sleep 2; \
	done; \
	echo "Service Bus emulator did not become healthy"; \
	$(COMPOSE) --profile test logs servicebus-emulator servicebus-sql; \
	exit 1

test-servicebus: servicebus-up
	$(COMPOSE) --profile test up -d postgres
	@deadline=$$((SECONDS + 60)); \
	until $(COMPOSE) exec -T postgres pg_isready -U stratum >/dev/null 2>&1; do \
		if [ "$$SECONDS" -ge "$$deadline" ]; then echo "postgres did not become ready"; exit 1; fi; \
		sleep 1; \
	done
	@$(COMPOSE) exec -T postgres psql -U stratum -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='stratum_test'" | grep -q 1 || $(COMPOSE) exec -T postgres createdb -U stratum stratum_test
	$(COMPOSE) run --rm -e DATABASE_URL="$(TEST_DB_DOCKER)" migrate
	cd services/ingest-api && $(TEST_SB_ENV) \
		go test -race -count=1 -tags=integration ./internal/broker -run TestServiceBusPublisherContract
	cd services/ai-worker && TEST_DATABASE_URL="$(TEST_DB)" $(TEST_SB_ENV) \
		uv run pytest -q tests/test_servicebus_dlq.py tests/test_servicebus_emulator.py

test-integration: servicebus-up
	# Recreate the test PgBouncer for a clean pool. The store test also resets
	# its own server connections after the migration down/up test (ADR-008).
	$(COMPOSE) --profile test up -d postgres pgbouncer redpanda redpanda-init azurite
	$(COMPOSE) --profile test up -d --force-recreate pgbouncer-test
	@$(COMPOSE) exec -T postgres psql -U stratum -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='stratum_test'" | grep -q 1 || $(COMPOSE) exec -T postgres createdb -U stratum stratum_test
	$(COMPOSE) run --rm -e DATABASE_URL="$(TEST_DB_DOCKER)" migrate
	cd services/ingest-api && TEST_DATABASE_URL="$(TEST_DB)" TEST_DATABASE_URL_PGBOUNCER="$(TEST_DB_POOLED)" \
		$(TEST_SB_ENV) go test -race -count=1 -p 1 -tags=integration ./...
	cd services/ai-worker && TEST_DATABASE_URL="$(TEST_DB)" \
		$(TEST_SB_ENV) uv run pytest -q tests/test_repository.py tests/test_servicebus_emulator.py
	$(COMPOSE) --profile test run --rm --build worker-test

dlq-list:
	$(COMPOSE) run --rm --build --no-deps worker stratum-dlq list --limit $(or $(LIMIT),100) --timeout $(or $(TIMEOUT),5) $(if $(AFTER),--after $(AFTER))

dlq-replay:
	@if [ -z "$(DOCUMENT)" ] && [ "$(ALL)" != "1" ]; then \
		echo "set DOCUMENT=<document_id> or ALL=1"; \
		exit 2; \
	fi
	$(COMPOSE) run --rm --build --no-deps worker stratum-dlq replay $(if $(DOCUMENT),--document $(DOCUMENT),--all) --limit $(or $(LIMIT),100) --timeout $(or $(TIMEOUT),5) $(if $(AFTER),--after $(AFTER)) $(if $(DRY),--dry-run)

test-drill:
	uv run --project services/ai-worker python scripts/drill/backup_restore_drill.py $(DRILL_ARGS)

test-e2e:
	$(COMPOSE) up -d postgres redpanda redpanda-init azurite
	@$(COMPOSE) exec -T postgres psql -U stratum -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='stratum_test'" | grep -q 1 || $(COMPOSE) exec -T postgres createdb -U stratum stratum_test
	$(COMPOSE) run --rm -e DATABASE_URL="$(TEST_DB_DOCKER)" migrate
	$(COMPOSE) --profile test run --rm --build worker-test

fmt:
	cd services/ingest-api && gofmt -w .
	cd services/ai-worker && uv run python -m compileall -q src

vet:
	cd services/ingest-api && go vet ./...

test-retrieval:
	python3 -m unittest discover -s loadtests/retrieval -p 'test_*.py'

test-guardrails:
	python3 -m unittest discover -s scripts/ci -p 'test_*.py'

check: vet test test-retrieval test-guardrails

smoke:
	bash scripts/smoke.sh

load:
	k6 run loadtests/ingest_spike.js

retrieval-eval:
	@: $${API_URL:?set API_URL to a stack with real embeddings}
	@: $${RETRIEVAL_PROVIDER_LABEL:?set RETRIEVAL_PROVIDER_LABEL}
	python3 loadtests/retrieval/run.py $(RETRIEVAL_ARGS)

clean:
	rm -rf services/ingest-api/bin services/ingest-api/coverage.out
