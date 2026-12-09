# Stratum

Stratum is an event-driven, multi-tenant document ingestion and hybrid search
backend. A Go API stores uploads and commits them with a transactional outbox.
A Python worker extracts text, runs structured extraction, embeds the chunks,
and writes them to PostgreSQL with pgvector. Everything runs locally on
Redpanda, Azurite and pgvector for €0.

**Status:** MVP acceptance is complete, including the tenant-scoped delete
follow-up. `make check`, `make test-integration`, `make test-e2e` and
`make smoke` pass. The GitHub
`smoke` job is green on `main`. The 50-client k6 spike passed and is
recorded in [`docs/benchmarks/2026-12-09-k6-spike.md`](docs/benchmarks/2026-12-09-k6-spike.md).
The kind/KEDA run, Terraform apply, a live Service Bus run and AKS deployment
are parked after the MVP.

The MVP scope and acceptance criteria are in [`docs/mvp.md`](docs/mvp.md).

## Quickstart

Requirements: Docker with Compose. Go and uv are only needed to run tests
outside the containers.

```bash
make up
# API:       http://localhost:8080
# Metrics:   http://localhost:9090/metrics (api), :9091 (relay), :9092 (worker)
# Jaeger:    http://localhost:16686
# Grafana:   http://localhost:3000
# Prometheus http://localhost:9190 (alerts in infra/observability/alerts.yaml)
```

The compose stack applies migrations and seeds a demo tenant with the API key
`dev-key-stratum`. Upload a file:

```bash
curl -sS -X POST http://localhost:8080/v1/documents \
  -H 'X-API-Key: dev-key-stratum' \
  -H 'Idempotency-Key: demo-1' \
  -F 'file=@README.md;type=text/markdown'

# {"document_id":"...","status":"PENDING","replayed":false}

curl -sS http://localhost:8080/v1/documents/<document_id> \
  -H 'X-API-Key: dev-key-stratum'
```

Search runs roughly two seconds after the worker indexes the document:

```bash
curl -sS -X POST http://localhost:8080/v1/search \
  -H 'X-API-Key: dev-key-stratum' \
  -H 'Content-Type: application/json' \
  -d '{"query":"transactional outbox","limit":5}'
```

Send the same `Idempotency-Key` again to get `200 OK` with the original
document. Send it with different bytes to get `422`.

### Kubernetes with kind

`infra/kind/` holds in-cluster Postgres, PgBouncer, Redpanda and Azurite plus a
bootstrap script. It installs KEDA and scales the worker on Redpanda lag:

```bash
bash infra/kind/bootstrap.sh
kubectl -n stratum port-forward svc/stratum-stratum-api 8080:8080
kubectl -n stratum get pods -l app.kubernetes.io/component=worker -w
```

The chart runs migrations as a pre-install hook and seeds `demo` /
`dev-key-stratum` when `seed.enabled` is true. See
[`infra/kind/README.md`](infra/kind/README.md).

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/documents` | Upload (multipart `file`, `Idempotency-Key` required) |
| GET | `/v1/documents/{id}` | Tenant-scoped document state |
| DELETE | `/v1/documents/{id}` | Delete the row, chunks and blob |
| POST | `/v1/search` | Hybrid search (`hybrid`, `vector`, `text`) |
| GET | `/healthz`, `/readyz` | Liveness and readiness |

The contract is [`contracts/openapi.yaml`](contracts/openapi.yaml). Event
envelopes are in [`contracts/events/`](contracts/events).

## Architecture

```text
client -> ingest-api -> Azurite (blob)
                    -> PostgreSQL: documents + outbox_events (one transaction)
outbox relay -> Redpanda (Kafka) or Azure Service Bus
             -> ai-worker: extract -> chunk -> embed -> structured extract
             -> PostgreSQL: document_chunks (halfvec) + INDEXED
```

The API, relay and worker continue the W3C `traceparent` stored on each outbox
event, so one upload trace spans all three services in Jaeger. Decisions and
trade-offs are recorded in [`docs/adr/`](docs/adr). The domain glossary is in
[`CONTEXT.md`](CONTEXT.md).

## Configuration

The API, relay and worker read environment variables. The most important:

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | required | Through PgBouncer in compose |
| `BROKER_BACKEND` | `kafka` | `kafka` or `servicebus` |
| `KAFKA_BROKERS` | `localhost:19092` | Comma separated |
| `SERVICEBUS_FQDN` | – | Required for `servicebus` |
| `STORAGE_BACKEND` | `azurite` | `azurite` or `azure` |
| `STORAGE_CONNECTION_STRING` | – | Required for `azurite` |
| `STORAGE_ACCOUNT_URL` | – | Required for `azure` (workload identity) |
| `EMBEDDING_PROVIDER` | `fake` | `fake` or `openai` |
| `LLM_PROVIDER` | `fake` | Worker only |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | – | Empty disables export |
| `MAX_UPLOAD_BYTES` | 33554432 | API and worker |

On Azure, no static secret is used: `STORAGE_BACKEND=azure` and
`BROKER_BACKEND=servicebus` authenticate with Workload Identity.

## Tests

```bash
make check         # vet, go test -race, pytest, contract tests
make test-integration  # migrations up/down, repository, real relay and PgBouncer searches
```

The unit suites use real Go code with in-memory adapters. Mocks are limited to
the LLM/embedding provider and the broker. Integration tests run against the
compose stack and skip when `TEST_DATABASE_URL` is unset.

## Known limits (v0.1.0)

- Uploads are buffered in memory up to `MAX_UPLOAD_BYTES` so the checksum can
  be computed before the blob write. Streaming with a tee is future work.
- Kafka retry delay is a worker-side wait (capped at 30 s), not a broker delay
  queue. Service Bus uses `abandon` and its native delivery count.
- A delivery that finds another live lease retries and never marks the document
  FAILED. On Service Bus that abandon is immediate, so a busy document can
  exhaust the delivery count while the first worker still runs.
- Tracing covers the upload, outbox publish and worker process spans. Span
  attributes are basic; there is no per-chunk span yet.
- `document.indexed.v1` is defined but not published yet.
- The search SLO measures API time. The embedding-provider call is measured
  separately (ADR-009).
- pgxpool does not expose a live waiter count, so the pool metric is
  `pg_pool_acquired_connections` plus an empty-acquire counter.

## License

Apache-2.0. See [`LICENSE`](LICENSE).
