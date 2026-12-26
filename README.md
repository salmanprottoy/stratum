# Stratum

[![ci](https://github.com/salmanprottoy/stratum/actions/workflows/ci.yml/badge.svg)](https://github.com/salmanprottoy/stratum/actions/workflows/ci.yml)
[![CodeQL](https://github.com/salmanprottoy/stratum/actions/workflows/github-code-scanning/codeql/badge.svg)](https://github.com/salmanprottoy/stratum/security/code-scanning)
[![Release](https://img.shields.io/github/v/release/salmanprottoy/stratum)](https://github.com/salmanprottoy/stratum/releases/latest)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
![Go 1.26+](https://img.shields.io/badge/Go-1.26%2B-00ADD8?logo=go&logoColor=white)
![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)

Stratum is an event-driven, multi-tenant document ingestion and hybrid search
backend. A Go API stores uploads and commits them with a transactional outbox.
A Python worker extracts text, runs structured extraction, embeds the chunks,
and writes them to PostgreSQL with pgvector. Everything runs locally on
Redpanda, Azurite and pgvector for €0.

## Key features

- **Strict tenant isolation:** SHA-256 API-key digests resolve one tenant per request; every query filters on `tenant_id`, and cross-tenant reads return `404`.
- **Reliable transactional outbox:** Uploads, retries, and stale-lease resets commit document state and `document.uploaded.v1` events atomically, published with `FOR UPDATE SKIP LOCKED`.
- **Hybrid RRF search:** PostgreSQL full-text search fused with `halfvec(1536)` pgvector cosine search (iterative HNSW scan) via Reciprocal Rank Fusion.
- **Claim-fenced worker pipeline & DLQ:** Per-claim UUID fencing tokens prevent stale workers from overwriting newer claims or retries; an external stale-lease sweeper lets KEDA scale workers `0..N`; `stratum-dlq` supports both Kafka and native Azure Service Bus dead-letter queues.
- **Shared per-tenant limits:** PostgreSQL-backed fixed-window rate limits, tenant-locked upload quotas, and monthly microdollar AI spend caps with pre-call reservations.
- **Zero-cost local stack & cloud-ready IaC:** Full Docker Compose + observability stack, kind/KEDA manifests, Terraform (Azure AKS, VNet, private PostgreSQL with PgBouncer, private Blob, AGC Gateway API TLS + WAF), Helm charts, backup/restore drill, and GitHub OIDC deploy workflow.

**Status:** MVP acceptance is complete, including tenant-scoped delete
(ticket 30), paginated document listing and tenant retry (ticket 45, PR #31),
claim-token worker fencing (ticket 49, PR #36), pre-cloud backend and AKS
preflight hardening (tickets 46–47, PR #32–#33), and open-source doc sync
(ticket 48, PR #34). `make check`, `make test-integration`, `make test-e2e`,
`make test-drill`, and `make smoke` pass in GitHub Actions CI on `main`, and
`CodeQL` is green. The 50-client k6 spike passed and is recorded in
[`docs/benchmarks/2026-12-09-k6-spike.md`](docs/benchmarks/2026-12-09-k6-spike.md).
The local kind/KEDA run (ticket 25: 1 to 5 to 1 worker pods across a
42,559-iteration k6 spike with 0.00% failed requests) and retrieval quality
tuning and baseline (ticket 35:
[`docs/benchmarks/2026-12-11-retrieval-quality.md`](docs/benchmarks/2026-12-11-retrieval-quality.md),
hybrid Hit@1 90.0%, MRR@10 0.950, nDCG@10 0.857; rerun after post-baseline
text-search fixes) are done. Terraform apply, a live Service Bus run and AKS
deployment remain open and gated on Azure credentials (ticket 34). The manual
GitHub OIDC deploy workflow (ticket 38), AKS observability stack (ticket 39),
AGC Gateway API TLS ingress with WAF and private PostgreSQL/Blob access
(ticket 41), opt-in edge diagnostics (ticket 44), and AKS preflight hardening
(ticket 47) have not been run against Azure yet.
See [`docs/deploy/github-oidc-deploy.md`](docs/deploy/github-oidc-deploy.md).

**Release:** [v0.2.0](https://github.com/salmanprottoy/stratum/releases/tag/v0.2.0)
publishes multi-arch (`linux/amd64`, `linux/arm64`), per-platform Trivy-scanned,
attested container images to GHCR:
`ghcr.io/salmanprottoy/stratum-ingest-api:v0.2.0` and
`ghcr.io/salmanprottoy/stratum-ai-worker:v0.2.0`. See
[`docs/releases/v0.2.0-notes.md`](docs/releases/v0.2.0-notes.md) (prior
source-only release: [v0.1.0](https://github.com/salmanprottoy/stratum/releases/tag/v0.1.0)).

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

### Azure AKS with GitHub OIDC

[`docs/deploy/github-oidc-deploy.md`](docs/deploy/github-oidc-deploy.md)
has the one-time bootstrap and the manual `deploy` workflow. The workflow
builds and pushes both images to ACR, plans and applies Terraform with remote
state, installs the observability stack, installs KEDA 2.21.1, installs the AGC
ALB Controller 1.13.1 and cert-manager v1.19.3, and deploys the chart with an
atomic Helm release. It uses GitHub OIDC and the `aks` environment; there is no
static Azure credential. Terraform creates a VNet with AKS, AGC, PostgreSQL and
private-endpoint subnets, an AGC frontend with a WAF policy in Prevention mode,
a private endpoint and zones for Blob and PostgreSQL, and a General Purpose
zone-redundant PostgreSQL server. It also adds a monthly subscription budget
alert, a `CanNotDelete` lock on the application resource group, and
`prevent_destroy` lifecycles for data services; the bootstrap locks the state
resource group and enables state blob versioning and soft delete. The workflow
requires `API_HOSTNAME` and `ACME_EMAIL`. After the first apply, create a DNS
CNAME from `API_HOSTNAME` to `terraform output -raw agc_frontend_fqdn` so
cert-manager can issue the certificate. Applying this version to a cluster from
before ticket 41 replaces AKS because the cluster moves into the module VNet.
After deploy, the workflow runs a bounded post-deploy smoke test through
port-forwards, then checks the Helm rollback path. If smoke fails, it verifies
the release marker and revision, never automatically rolls back an existing
release because schema compatibility with the baseline cannot be confirmed
after an earlier failed upgrade, and uninstalls only a first install or
non-live release that deployed the expected baseline revision after re-checking
ownership. The deploy step uses `--atomic`, which can still roll back a failed
upgrade before smoke. The workflow has not run against Azure yet. The manual break-glass path is
[`docs/deploy/aks-servicebus-runbook.md`](docs/deploy/aks-servicebus-runbook.md).

The observability chart in `infra/observability` deploys the OpenTelemetry
collector, Jaeger, Prometheus with the SLO and public edge rules from
`alerts.yaml`, Alertmanager, and Grafana with the `Stratum pipeline` dashboard.
The rules add 5xx, `auth_overloaded_total` and certificate-expiry alerts, and
Prometheus scrapes cert-manager metrics on port 9402. The collector Service is
`otel-collector.observability.svc.cluster.local:4317`, which matches
`values-aks.yaml`. Prometheus discovers every app Pod through headless
`*-metrics` Services, including Pods that are not ready. The observability
NetworkPolicies limit Pod-to-Pod access to the collector, Prometheus,
Alertmanager, Grafana, Jaeger and cert-manager metrics. The stack has no
Ingress; use `kubectl port-forward` to open Prometheus, Alertmanager, Grafana or
Jaeger. The API ingress is separate: when `ingress.enabled` is true the chart
renders an AGC `Gateway`, HTTPS `HTTPRoute`, HTTP-to-HTTPS redirect `HTTPRoute`,
cert-manager `Issuer` and `Certificate`, and a
`WebApplicationFirewallPolicy`; the API NetworkPolicy allows port 8080 only
from the AGC subnet CIDR. Alertmanager has no external notification receiver by
default. The optional `alertmanager.webhook.url` value enables an HTTPS webhook
receiver with restricted public TCP 443 egress; Terraform has an opt-in
`enable_edge_diagnostics` switch for AGC access and WAF firewall logs in Log
Analytics. Both are off by default and have not run against Azure.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/documents` | List tenant documents (`status`, `limit`, `cursor`; newest first) |
| POST | `/v1/documents` | Upload (multipart `file`, `Idempotency-Key` required) |
| GET | `/v1/documents/{id}` | Tenant-scoped document state |
| DELETE | `/v1/documents/{id}` | Delete the row, chunks and blob |
| POST | `/v1/documents/{id}/retry` | Retry a tenant's `FAILED` document |
| POST | `/v1/search` | Hybrid search (`hybrid`, `vector`, `text`) |
| GET | `/healthz`, `/readyz` | Liveness and readiness |

`GET /v1/documents` returns `{"documents": [...], "next_cursor": ...}`.
Pass `next_cursor` as `cursor` with optional `status` and `limit` (1 to 100,
default 20). `POST /v1/documents/{id}/retry` returns `202` with `PENDING` for
a `FAILED` document and queues a new `document.uploaded.v1` outbox event in one
transaction; other states return `409` with `document_not_failed`.

The contract is [`contracts/openapi.yaml`](contracts/openapi.yaml). Event
envelopes are in [`contracts/events/`](contracts/events). Per-tenant limits
return `429` with `application/problem+json` codes `rate_limited`,
`upload_quota_exceeded` or `ai_spend_cap_exceeded`; see
[`docs/tenant-limits.md`](docs/tenant-limits.md).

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

The API, relay, worker and sweeper read environment variables. The most important:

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
| `RATE_LIMIT_REQUESTS` | `600` | Requests per tenant window; `0` disables |
| `RATE_LIMIT_WINDOW` | `1m` | Fixed rate-limit window |
| `TENANT_MAX_DOCUMENTS` | `1000` | Document rows per tenant; `0` disables |
| `TENANT_MAX_STORAGE_BYTES` | `1073741824` | Stored bytes per tenant (`1 GiB`); `0` disables |
| `AI_MONTHLY_BUDGET_USD` | `10` | Per-tenant AI spend cap per UTC month |
| `EMBEDDING_PRICE_PER_MILLION_TOKENS` | `0.02` | API and worker embedding price |
| `LLM_INPUT_PRICE_PER_MILLION_TOKENS` | `0.15` | Worker extraction input price |
| `LLM_OUTPUT_PRICE_PER_MILLION_TOKENS` | `0.60` | Worker extraction output price |
| `LLM_MAX_OUTPUT_TOKENS` | `500` | Worker extraction output limit |
| `OUTBOX_RETENTION` | `720h` | Published outbox rows older than this are deleted; `0` keeps them |
| `CLAIM_LEASE_SECONDS` | 600 | How long a `PROCESSING` claim stays live |
| `LEASE_SWEEP_SECONDS` | 60 | How often the sweeper checks for expired claims |
| `LEASE_SWEEP_BATCH` | 100 | Maximum documents requeued per sweep |

On Azure, no static secret is used: `STORAGE_BACKEND=azure` and
`BROKER_BACKEND=servicebus` authenticate with Workload Identity.

Per-tenant request rate limits, upload quotas and AI spend caps share
PostgreSQL state across replicas; see [`docs/tenant-limits.md`](docs/tenant-limits.md)
for defaults, `429` codes and the spend reservation model. Local compose and
kind disable the request and upload limits for smoke and load runs; Helm and
AKS defaults stay finite.

An always-on sweeper next to the relay runs every `LEASE_SWEEP_SECONDS`;
compose runs it as its own service. A `PROCESSING` document older than
`CLAIM_LEASE_SECONDS` goes back to `PENDING`, and one new outbox event is queued
in the same transaction. The relay publishes it. Keeping the sweeper outside
the worker means KEDA can still scale workers to zero. `SKIP LOCKED` prevents
multiple sweepers from taking the same row.

## Tests

```bash
make check             # vet, go test -race, pytest, contract tests
make test-servicebus   # Service Bus emulator, DLQ admin and replay tests (with PostgreSQL)
make test-integration  # migrations up/down, repository, real relay, Service Bus and PgBouncer searches
make test-e2e          # retry end-to-end tests with real API, relay, worker and Azurite
make test-drill        # PostgreSQL dump/restore, Blob restore and Terraform state version recovery drill
```

`make test-servicebus` starts the test-only Service Bus emulator and SQL Edge
containers from `infra/docker-compose.yml`, waits for the emulator health
endpoint, starts PostgreSQL and applies migrations, and runs the Go publisher
test plus the Python DLQ unit tests, consumer tests and emulator contract tests
(including native DLQ listing, replay settlement and a real repository/outbox
replay). The emulator accepts only a static test connection string,
which the tests read from `TEST_SERVICEBUS_CONNECTION_STRING`; production
config and the Helm chart still use workload identity and never read a Service
Bus connection string. The emulator queue mirrors the Terraform queue settings
except `DefaultMessageTimeToLive`: the emulator caps it at `PT1H` while
production uses `P30D`. The emulator is for development and test use only and
accepts the Microsoft EULA in the `test` profile.

`make test-drill` runs the automated backup and restore drill in
[`docs/deploy/backup-restore-drill.md`](docs/deploy/backup-restore-drill.md)
against throwaway PostgreSQL 17 and Azurite containers plus a local Terraform
state fixture. It needs Docker, Go, `uv` and the Terraform version pinned in
`.terraform-version`; it needs no Azure credentials.

`make test-e2e` runs the `worker-test` suite against real PostgreSQL,
Redpanda and Azurite. In addition to direct worker retry and DLQ tests, it
starts the real API and relay binaries and the real worker process, stages a
valid document as `FAILED`, calls `POST /v1/documents/{id}/retry`, and waits
for the relay and worker to restore the document to `INDEXED` with a chunk
that search can find. The same suite runs at the end of
`make test-integration` and in the CI integration job.

The unit suites use real Go code with in-memory adapters. Mocks are limited to
the LLM/embedding provider and the broker. Integration tests run against the
compose stack and skip when their `TEST_*` variables are unset.

## Dead letters and retention

Failed events stay on the Kafka `<topic>.dlq` topic for 30 days, or on the
native Service Bus dead-letter queue for the queue TTL (30 days in production).
The worker marks the document `FAILED` with the same code before it
dead-letters the event.

On the local Kafka stack, list and replay them from the repository root. The
targets run a one-shot worker container, so the broker name resolves on the
compose network:

```bash
make dlq-list
make dlq-replay DOCUMENT=<document_id>
make dlq-replay ALL=1
make dlq-replay ALL=1 DRY=1
```

A bare `make dlq-replay` exits with an error; set `DOCUMENT` or `ALL=1`.

### Kafka dead letters

`make dlq-list` reads one page and does not commit an offset. If events
remain, it prints a cursor on stderr:

```text
showing 100 of at least 120; continue with --after 0:100
```

Run the next page with `AFTER=0:100 make dlq-list`. `LIMIT` sets the page size.
A cursor is a comma-separated `PARTITION:OFFSET` list and names the first event
of the next page. A timed-out page says so on stderr and prints the cursor when
one exists, so a partial list never looks complete.

`make dlq-replay ALL=1` follows the cursor and walks the whole topic, page by
page. `make dlq-replay DOCUMENT=<id>` scans pages until it finds that document,
so an event beyond the first page is reachable. `DRY=1` queues nothing and does
not query document state; it counts the parseable events that would be
attempted. Run without `DRY=1` for the final skip summary.

If a read does not reach the DLQ end, replay marks the walk incomplete, prints
the cursor when available, and exits nonzero. Retry with `TIMEOUT=30` (or
`--timeout`), or resume with `AFTER`. A list that reads nothing before the
timeout also exits nonzero.

Replay returns a `FAILED` document to `PENDING` and queues a new outbox event
in the same transaction. The relay publishes it, so a crash cannot leave the
document `PENDING` without an event. A document that is `PENDING`, `INDEXED` or
otherwise not `FAILED` is skipped. A second `ALL=1` run therefore adds no
outbox rows and prints a reason, for example:

```text
replayed 0; skipped 120; failed 0
skipped 120: document is not FAILED (already PENDING, INDEXED, in flight or missing)
```

The relay deletes published outbox rows older than `OUTBOX_RETENTION` (720h by
default; `0` keeps every row). Unpublished rows are never deleted.

### Service Bus dead letters

Run `stratum-dlq` with the Service Bus backend. Production uses
`DefaultAzureCredential`; the tool does not read a Service Bus connection
string:

```bash
export BROKER_BACKEND=servicebus
export SERVICEBUS_FQDN=<namespace>.servicebus.windows.net
export SERVICEBUS_QUEUE=documents
export DATABASE_URL=<postgres-url>
stratum-dlq list --limit 100 --timeout 5
stratum-dlq list --after 42
stratum-dlq replay --all --dry-run
stratum-dlq replay --document <document_id>
```

`list` peeks the native dead-letter queue without locking or removing
messages. It shows `SEQUENCE`, document, error reason, attempt and time.
`--after` takes a sequence number from the previous page (the first sequence to
return). A peek can return fewer messages than requested, so the tool probes
the next sequence number to print a cursor when more messages remain. A dry
run only peeks and never opens PostgreSQL. Non-dry-run replay consumes from the
dead-letter head, so it rejects `--after`.

Service Bus replay receives messages with peek-lock. It returns a `FAILED`
document to `PENDING` and queues a new outbox event in the same transaction,
then completes the message only when that requeue succeeds. Messages that are
skipped (not `FAILED`), do not parse, or fail the database call stay in the
dead-letter queue and are abandoned so they are immediately visible for a later
run. Redelivered duplicate sequence numbers are ignored and abandoned. The
command exits nonzero on database failures. If messages remain that the scan
did not see (for example, a dead letter locked by another receiver), it marks
the run incomplete and exits nonzero. `--document` processes only matching
document events and leaves other messages untouched. A second replay prints
the same skip reasons as Kafka.

The operator identity needs `Azure Service Bus Data Receiver` on the queue; the
worker identity already has receiver and sender roles. For an AKS operator pod,
see section 10.2 of
[`docs/deploy/aks-servicebus-runbook.md`](docs/deploy/aks-servicebus-runbook.md).

## Known limits (v0.2.0)

- Uploads are buffered in memory up to `MAX_UPLOAD_BYTES` so the checksum can
  be computed before the blob write. Streaming with a tee is future work.
- Kafka retry delay is a worker-side wait (capped at 30 s), not a broker delay
  queue. Service Bus waits the retry delay before `abandon` for ordinary
  transient failures and uses its native delivery count, with
  `AutoLockRenewer` covering long processing runs.
- A delivery that finds another live lease is rescheduled after at least 30 s
  and never marks the document FAILED. On Service Bus the worker schedules a
  fresh copy and completes the current message. The copy starts at delivery
  count 1, so a live lease cannot exhaust the broker count and dead-letter a
  document that is still indexing.
- Tracing covers the upload, outbox publish and worker process spans. Span
  attributes are basic; there is no per-chunk span yet.
- `document.indexed.v1` is defined but not published yet.
- The Service Bus adapter has unit tests and local emulator contract tests for
  the publisher, consumer, scheduled busy retry and native DLQ listing/replay,
  but no live Azure namespace test in this repository. The worker identity
  needs both `Azure Service Bus Data Receiver` and `Azure Service Bus Data
  Sender` on the queue. The sender role is required for busy reschedules. The
  live Service Bus DLQ operator run against Azure remains open in ticket 34.
- The backup and restore drill proves the local PostgreSQL dump/restore, Blob
  copy/restore and Terraform state version recovery paths in
  [`docs/deploy/backup-restore-drill.md`](docs/deploy/backup-restore-drill.md).
  The live Azure cutover and recovery run (state rm/import migration, lock
  lifecycle, Service Bus freeze, live Blob backup target) remains open in
  ticket 34.
- The GitHub OIDC deploy workflow, bootstrap and AKS observability stack have
  not run against Azure. Live AKS evidence remains open in ticket 34.
  Prometheus and Jaeger use emptyDir storage. Alertmanager has no external
  notification receiver unless the optional `ALERT_WEBHOOK_URL` secret is set;
  webhook delivery is not live-tested.
- The AGC TLS ingress, cert-manager HTTP-01 issuance, WAF rules, private
  endpoints/DNS and zone-redundant PostgreSQL failover have not run against
  Azure. AGC WAF supports DRS 2.1 only and has no rate-limit rule; per-tenant
  limits in the application remain the request rate control. Edge diagnostics
  are opt-in and off by default; live AGC log ingestion, Log Analytics table
  names and certificate expiry alerts from the cert-manager scrape have not
  run against Azure. The API hostname
  needs a manual DNS CNAME to the AGC frontend before a certificate is issued.
  The default PostgreSQL SKU `GP_Standard_D2ds_v5` uses zone-redundant HA in
  zones 1 and 2 and roughly doubles database compute cost. The observability
  stack remains port-forward only. Applying the VNet-based Terraform to a
  cluster from before ticket 41 would replace AKS.
- The search SLO measures API time. The embedding-provider call is measured
  separately (ADR-009).
- pgxpool does not expose a live waiter count, so the pool metric is
  `pg_pool_acquired_connections` plus an empty-acquire counter.
- Tenant limits use deployment-wide defaults. Per-tenant overrides are future
  work, and a crash after an AI spend reservation can keep the conservative
  estimate charged until the month ends (never allowing overspend).

## Project structure

```text
services/ingest-api/   Go API, outbox relay, migrate and seed binaries (hexagonal layout)
services/ai-worker/    Python async worker, stale-lease sweeper and stratum-dlq CLI
migrations/            Reversible PostgreSQL + pgvector SQL migrations (0001-0006)
contracts/             OpenAPI 3.1 spec and versioned JSON event schemas
infra/                 Docker Compose, Service Bus emulator, kind/KEDA, Helm charts, Terraform
loadtests/             k6 ingestion spike and hybrid-search retrieval eval harness
scripts/               Smoke test, backup/restore drill, OIDC bootstrap and CI guardrails
docs/                  MVP scope, ADRs, benchmarks, deploy runbooks and tenant-limits guide
.scratch/stratum/      Internal numbered roadmap tickets (01-49)
```

## Contributing & community

Contributions, bug reports, and feature ideas are welcome!

- Read [`CONTRIBUTING.md`](CONTRIBUTING.md) for local setup, test-first workflow, and PR guidelines.
- Report a bug via [Bug report](https://github.com/salmanprottoy/stratum/issues/new?template=bug_report.yml) or suggest a change via [Feature request](https://github.com/salmanprottoy/stratum/issues/new?template=feature_request.yml).
- Follow our [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md).
- Report security, credential, or tenant-isolation vulnerabilities privately via [`SECURITY.md`](SECURITY.md).
- Explore the domain model and invariants in [`CONTEXT.md`](CONTEXT.md) and architecture decisions in [`docs/adr/`](docs/adr/).

## License

Apache-2.0. See [`LICENSE`](LICENSE).
