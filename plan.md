# Stratum (`stratum`): Event-Driven Multi-Tenant AI Document Pipeline for Kubernetes & Cloud Queues

> **License:** Apache-2.0 | **Status:** Architecture & v0.1.0 Implementation Blueprint  
> **Core Stack:** Go 1.23+ (`chi`, `pgx/v5`, `franz-go` Kafka, `azservicebus` + `azidentity`), Python 3.12 (`pydantic`, `asyncpg`, `pgvector halfvec`), PostgreSQL 17 + PgBouncer, Azure AKS + Terraform + Workload Identity (OIDC), Helm + KEDA, OpenTelemetry, Prometheus/Grafana

---

## 1. Overview, Problem Statement & Open-Source Vision

**Stratum** is an Apache-2.0 open-source **event-driven document ingestion, AI structured-extraction, and multi-tenant hybrid search pipeline**. Built with a Go ingestion/query gateway, a Python async AI worker, PostgreSQL + `pgvector`, and Kubernetes-native autoscaling (Helm + KEDA), it solves reliable asynchronous document indexing for cloud-native teams.

### Why Stratum Exists
Production document-indexing services frequently break under real multi-tenant traffic due to four architectural issues:
1. **Dual-write inconsistency:** Writing document state to PostgreSQL and immediately firing a queue message leaves orphaned `PENDING` rows whenever a pod crashes between the two calls.
2. **Duplicate client retries & poison-pill stalls:** Retried uploads waste LLM/embedding spend without strict per-tenant `Idempotency-Key` enforcement, while malformed PDFs loop forever without Dead-Letter Queue (DLQ) isolation.
3. **Ineffective CPU autoscaling:** Python LLM/embedding workers spend most of their time waiting on network I/O, so CPU utilization stays low even while thousands of documents wait in the queue.
4. **Vendor lock-in & secret sprawl:** Hardcoding cloud-only queue SDKs and embedding static connection strings in Kubernetes Secrets complicates local development and violates zero-trust security posture.

### Design Principles & Non-Goals
- **Transactional Outbox + Idempotency:** Every document state transition and broker event is atomically committed inside PostgreSQL before relay publication.
- **Portable Broker Port + Passwordless Auth:** Run 100% locally on Redpanda (Kafka via `franz-go`) + Azurite at €0, or deploy to Azure AKS using **OIDC Workload Identity** and **Azure Service Bus** with zero static secrets in pods.
- **Explicit Non-Goals:** Stratum v0.1.0 is a backend document ingestion/indexing engine and search API; it does not ship an end-user CRM or document-editing UI.

---

## 2. System Architecture

Stratum separates synchronous multi-tenant API concerns (Go) from asynchronous I/O-bound AI extraction and embedding workloads (Python) using a versioned **Transactional Outbox** and **KEDA queue-depth autoscaling**.

### Container & Cloud Topology (AKS + Workload Identity + KEDA)

```mermaid
flowchart LR
    Client["Multi-Tenant API Client"] -->|"HTTPS + Bearer/API Key + Idempotency-Key"| Ing["Go Ingest & Query API (services/ingest-api)"]
    Ing -->|"Managed Identity / Azurite"| Blob["Object Storage (Azure Blob / Azurite)"]
    Ing -->|"SQL Transaction: doc row + outbox_events"| PG[("PostgreSQL 17 + pgvector + PgBouncer")]

    Relay["Go Outbox Relay (Poll / SKIP LOCKED)"] -->|Read pending outbox| PG
    Relay -->|"Kafka (franz-go) OR Azure Service Bus (OIDC)"| Broker["Event Broker + Dead-Letter Queue (DLQ)"]

    KEDA["KEDA ScaledObject (Queue Lag / Depth 0..10 Pods)"] -.->|"Autoscales"| Worker
    Broker -->|"document.uploaded.v1"| Worker["Python AI Extraction Worker (services/ai-worker)"]
    Worker -->|"Fetch raw blob"| Blob
    Worker -->|"Structured JSON Extract + Batch Embed"| LLM["LLM & Embedding Provider (Retry + Circuit Breaker)"]
    Worker -->|"Bulk upsert tenant_chunks (halfvec)"| PG
    Worker -.->|"Poison message after 3 attempts"| DLQ["Dead-Letter Queue + Alert"]

    Ing -.->|OTLP| OTel["OpenTelemetry Collector"]
    Worker -.->|OTLP| OTel
    OTel --> Prom["Prometheus + Grafana"]
    OTel --> Jaeger["Jaeger / Tempo Traces"]
```

### Idempotent Ingestion & Outbox Sequence

```mermaid
sequenceDiagram
    autonumber
    participant C as "Tenant Client"
    participant G as "Go Ingest API"
    participant S as "Blob Storage"
    participant P as "PostgreSQL (ACID)"
    participant B as "Broker (Kafka / Service Bus)"
    participant W as "Python AI Worker"

    C->>G: "POST /v1/documents (Idempotency-Key, X-Correlation-ID)"
    G->>P: "Check (tenant_id, idempotency_key)"
    alt "Already exists"
        P-->>G: "Existing document record"
        G-->>C: "200 OK (idempotent replay, no duplicate work)"
    else "New upload"
        G->>S: "Stream raw file -> blob_uri"
        G->>P: "BEGIN; INSERT documents (PENDING); INSERT outbox_events; COMMIT;"
        G-->>C: "202 Accepted (document_id, status=PENDING)"
        G->>B: "Outbox Relay publishes document.uploaded.v1 + traceparent"
        B->>W: "Deliver event to scaled worker pod"
        W->>S: "Download blob_uri"
        W->>W: "Parse + Pydantic LLM extract + batch embeddings"
        alt "Valid extraction"
            W->>P: "BEGIN; INSERT document_chunks; UPDATE documents SET status=INDEXED; COMMIT;"
            W->>B: "Ack message"
        else "Permanent parse/schema failure after 3 retries"
            W->>P: "UPDATE documents SET status=FAILED, error_code=..."
            W->>B: "Route to DLQ (poison message isolated)"
        end
    end
```

---

## 3. Architecture Decision Records (ADRs)

### ADR-001: Pluggable Broker Port (`franz-go` Kafka + Azure Service Bus) vs. Single SDK Coupling
- **Status:** Accepted
- **Context:** Cloud deployments frequently run on Azure Service Bus or Managed Kafka, while contributors need an instant €0 local workflow on macOS/Linux without cloud credentials.
- **Options Considered:**
  1. Couple business handlers directly to a single proprietary queue SDK.
  2. Define a small `EventPublisher` / `EventConsumer` interface with two swappable adapters: **`franz-go` / `aiokafka`** (for Redpanda locally or Kafka clusters) and **Azure Service Bus** (authenticated via `DefaultAzureCredential` / Workload Identity on AKS).
- **Decision:** Implement the broker port with both `franz-go`/Kafka and Azure Service Bus selected via `BROKER_BACKEND=kafka|servicebus`.
- **Consequences / Trade-offs:**
  - *Gained:* Zero-cost offline local development with Redpanda, pure-Go Kafka protocol efficiency, and native Azure Service Bus integration in cloud environments.
  - *Given up:* ~150 lines of adapter glue and dual-driver contract tests.

### ADR-002: Transactional Outbox Pattern vs. Direct Publish After DB Commit
- **Status:** Accepted
- **Context:** Publishing directly to a broker right after committing a database transaction creates a distributed dual-write race if the process terminates before the publish finishes.
- **Options Considered:**
  1. Insert DB row, then fire-and-forget publish to broker.
  2. Insert `documents` and `outbox_events` inside one PostgreSQL transaction; run a Go relay polling `FOR UPDATE SKIP LOCKED`, publishing with retry, and marking `published_at`.
- **Decision:** Adopt the Transactional Outbox pattern.
- **Consequences / Trade-offs:**
  - *Gained:* Guaranteed at-least-once event delivery consistent with persisted document state.
  - *Given up:* ~50–200ms relay polling latency (negligible relative to LLM extraction) and idempotent consumer requirements.

### ADR-003: Azure Workload Identity (OIDC Federated Credentials) vs. Kubernetes Secrets
- **Status:** Accepted
- **Context:** Storing static storage keys or Service Bus connection strings in Kubernetes `Secret` manifests increases blast radius and key-rotation burden.
- **Options Considered:**
  1. Static credentials mounted via Kubernetes Secrets or environment variables.
  2. Configure AKS with `oidc_issuer_enabled = true` and `workload_identity_enabled = true`, bind User-Assigned Managed Identities via `azurerm_federated_identity_credential` to K8s ServiceAccounts, and authenticate via `DefaultAzureCredential` across Go, Python, and KEDA (`podIdentity.azureWorkload.enabled=true`).
- **Decision:** Enforce passwordless OIDC Workload Identity across all cloud components in Terraform + Helm.
- **Consequences / Trade-offs:**
  - *Gained:* Zero long-lived credentials in cluster pods and least-privilege RBAC per microservice.
  - *Given up:* Requires explicit local emulator toggle (`STORAGE_AUTH=emulator`) for Azurite/local compose runs.

### ADR-004: KEDA Event-Driven Autoscaling vs. CPU-Based HPA for AI Workers
- **Status:** Accepted
- **Context:** I/O-bound Python AI workers spend most wall time awaiting external LLM and embedding requests, leaving CPU below HPA thresholds during traffic bursts.
- **Options Considered:**
  1. Standard Kubernetes HPA targeting 70% CPU utilization.
  2. **KEDA `ScaledObject`** scaling `ai-worker` from `0` to `10` pods based on **Azure Service Bus queue length** (or **Kafka consumer group lag** in Kafka/local mode).
- **Decision:** Install KEDA via Helm and autoscale workers strictly on queue/topic lag.
- **Consequences / Trade-offs:**
  - *Gained:* True scale-to-zero idle cost (`0` pods when idle) and rapid scale-out during batch uploads.
  - *Given up:* Requires configuring `terminationGracePeriodSeconds` properly so in-flight extractions finish gracefully on scale-in.

---

## 4. Tech Stack & Local-First (€0) Development Strategy

| Layer | Cloud / Production (Azure AKS) | Free Local macOS Stack (€0) |
|---|---|---|
| **Ingest & Query API** | Go 1.23+, `chi`, `pgx/v5`, `franz-go` / `azservicebus` | Identical Go binary in Docker Compose / `kind` |
| **AI Worker** | Python 3.12, Pydantic v2, `asyncpg`, `pgvector`, `pypdf` | Identical Python worker (`uv`) |
| **Database & Pool** | Azure Database for PostgreSQL Flexible Server (`pgvector`) + PgBouncer | `pgvector/pgvector:pg17` + PgBouncer container |
| **Object Storage** | Azure Blob Storage (`DefaultAzureCredential`) | **Azurite** (official Azure Blob emulator container) |
| **Event Broker** | Azure Service Bus (Queues + DLQ) or Managed Kafka | **Redpanda** (single-binary Kafka-compatible container) |
| **Autoscaling** | KEDA (`ScaledObject` on Service Bus / Kafka lag) via Helm | KEDA installed into local **`kind`** cluster scaling on Redpanda lag |
| **IaC & Containers** | Terraform (`infra/terraform/azure/`) + ACR + AKS | `terraform fmt/validate` + `tflint` + `checkov` + local `kind` registry |
| **Load & E2E Test** | `k6` load suite + `pytest` contract tests | Runs 100% locally against `docker-compose.yml` & `kind` |

---

## 5. Target Repository & Directory Layout

```text
stratum/
├── LICENSE                         # Apache-2.0
├── CONTRIBUTING.md                 # Local dev setup, contract testing, PR checklist
├── SECURITY.md                     # Multi-tenant isolation & vulnerability reporting policy
├── .github/workflows/
│   └── ci.yml                      # Go test/race, Python pytest, SQL migrations, TF validate, Helm lint, k6 smoke
├── contracts/
│   ├── openapi.yaml                # OpenAPI 3.1 spec (POST /v1/documents, GET /v1/documents/{id}, POST /v1/search)
│   └── events/
│       ├── document_uploaded.v1.json
│       └── document_indexed.v1.json
├── migrations/
│   ├── 0001_init_schema.up.sql     # tenants, documents, document_chunks (halfvec), outbox_events
│   └── 0001_init_schema.down.sql
├── services/
│   ├── ingest-api/                 # Go 1.23+ service
│   │   ├── cmd/{api,relay}/main.go
│   │   └── internal/{http,outbox,broker,storage,search,telemetry}/
│   └── ai-worker/                  # Python 3.12+ async consumer + structured LLM extractor
│       ├── pyproject.toml
│       └── src/{consumer,extractor,chunker,repository,telemetry}.py
├── infra/
│   ├── docker-compose.yml          # Postgres(pgvector), Redpanda, Azurite, OTel Collector, Prometheus, Grafana
│   ├── helm/stratum/               # Chart.yaml, values.yaml, values-aks.yaml, values-kind.yaml, KEDA ScaledObject, PDB, NetworkPolicy
│   └── terraform/azure/            # main.tf (AKS OIDC+WorkloadID, Federated Creds, Service Bus, Blob, Postgres Flex, ACR)
├── loadtests/
│   └── ingest_spike.js             # k6 load script simulating 50-client burst + idempotency checks
└── README.md
```

---

## 6. Core Technical Contracts

### 6.1 Multi-Tenant PostgreSQL Schema (`migrations/0001_init_schema.up.sql`)

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE tenants (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    slug        TEXT NOT NULL UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE documents (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    filename        TEXT NOT NULL,
    blob_uri        TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'INDEXED', 'FAILED')),
    error_code      TEXT,
    extracted_meta  JSONB NOT NULL DEFAULT '{}',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, idempotency_key)
);

CREATE INDEX idx_docs_tenant_status_created
    ON documents (tenant_id, status, created_at DESC);

CREATE TABLE document_chunks (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id       UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    document_id     UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index     INTEGER NOT NULL,
    content         TEXT NOT NULL,
    search_vector   TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
    embedding       HALFVEC(1536) NOT NULL,
    entities        JSONB NOT NULL DEFAULT '{}',
    UNIQUE (document_id, chunk_index)
);

CREATE INDEX idx_chunks_tenant_doc ON document_chunks (tenant_id, document_id);
CREATE INDEX idx_chunks_fts_gin ON document_chunks USING gin (search_vector);
CREATE INDEX idx_chunks_entities_gin ON document_chunks USING gin (entities);
CREATE INDEX idx_chunks_hnsw ON document_chunks USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE TABLE outbox_events (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL,
    event_type      TEXT NOT NULL,
    correlation_id  TEXT NOT NULL,
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    published_at    TIMESTAMPTZ
);

CREATE INDEX idx_outbox_unpublished ON outbox_events (created_at ASC) WHERE published_at IS NULL;
```

### 6.2 Versioned Event Envelope (`contracts/events/document_uploaded.v1.json`)

```json
{
  "event_id": "550e8400-e29b-41d4-a716-446655440000",
  "event_type": "document.uploaded.v1",
  "schema_version": "1.0",
  "tenant_id": "2c8d1b5c-7d3e-4d4a-9c52-1a2b3c4d5e6f",
  "correlation_id": "req-91a8b2c4",
  "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
  "occurred_at": "2026-12-09T14:00:00Z",
  "payload": {
    "document_id": "8a1c3f90-2d1a-4c32-a910-771122334455",
    "blob_uri": "az://documents/tenant-a/8a1c3f90.pdf",
    "content_type": "application/pdf",
    "byte_size": 248192
  }
}
```

---

## 7. Reliability, Observability, SLOs & Security

### Distributed Tracing & Golden Signals
- Go API extracts/generates `X-Correlation-ID` + W3C `traceparent`, stores them on `outbox_events`, injects them into broker message headers (`franz-go` Record Headers / Azure Service Bus `ApplicationProperties`), and Python Worker continues the exact distributed span through extraction and indexing.
- **Prometheus Metrics:** `ingest_requests_total{status}`, `outbox_unpublished_count`, `broker_consumer_lag`, `worker_processing_duration_seconds`, `dlq_messages_total{error_code}`, `pg_pool_waiting_connections`.

### Service-Level Objectives (SLOs)

```yaml
service: stratum-pipeline
slos:
  - name: ingest-and-search-availability
    sli: count(http_status < 500) / count(total_requests)
    target: 99.9%
    burn_rate_alerts:
      - severity: critical
        short_window: 5m
        long_window: 1h
        factor: 14.4
  - name: hybrid-search-latency
    sli: histogram_quantile(0.95, search_request_duration_seconds)
    target: "< 200ms"
  - name: async-indexing-freshness
    sli: histogram_quantile(0.95, time_from_upload_to_indexed_seconds)
    target: "< 30s"
  - name: dlq-poison-rate
    sli: count(dlq_messages_total) / count(document_uploaded_total)
    target: "< 0.5%"
```

### Security & Failure-Mode Matrix

| Scenario | Protection Mechanism |
|---|---|
| Cross-tenant data leak | Strict `WHERE tenant_id = $1` scoping on every Go search query and worker operation, verified by automated multi-tenant isolation tests (`Tenant A` cannot retrieve `Tenant B` chunks). |
| Duplicate client retries | `(tenant_id, idempotency_key)` unique constraint returns original `200 OK` document state without re-triggering LLM extraction. |
| Poison PDF / invalid LLM JSON | Max 3 exponential-backoff attempts -> document marked `FAILED` with stable `error_code` -> message routed to DLQ so healthy tenants never stall. |
| Secret compromise inside cluster | Zero static secrets in pods: AKS **Workload Identity (OIDC)** mints short-lived federated tokens bound strictly to each Kubernetes ServiceAccount. |

---

## 8. Infrastructure as Code (Azure Terraform + Helm + KEDA) & CI

### Terraform (`infra/terraform/azure/`)
- `azurerm_kubernetes_cluster`: `oidc_issuer_enabled = true`, `workload_identity_enabled = true`, Azure RBAC enabled.
- `azurerm_user_assigned_identity` + `azurerm_federated_identity_credential`: least-privilege identities for `ingest-api` (Blob write + Service Bus send) and `ai-worker` (Blob read + Service Bus receive/DLQ + KEDA queue inspection).
- `azurerm_servicebus_namespace`, `azurerm_servicebus_queue` (max delivery count = 3, automatic DLQ enabled), `azurerm_storage_account` (private Blob container), `azurerm_postgresql_flexible_server` (`pgvector` allowlisted), `azurerm_container_registry`.

### Helm + KEDA (`infra/helm/stratum/`)
- Installs KEDA with `podIdentity.azureWorkload.enabled=true`.
- **`ScaledObject` (`templates/keda-scaledobject.yaml`):**
  - Cloud mode: scales `ai-worker` `minReplicaCount: 0`, `maxReplicaCount: 10` when Azure Service Bus `messageCount > 5`.
  - Local `kind` mode: scales `ai-worker` `minReplicaCount: 1`, `maxReplicaCount: 5` on Redpanda/Kafka `lagThreshold: "5"`.
- Distroless non-root Go image (`~18 MB`) + slim non-root Python worker image, readiness/liveness probes, `PodDisruptionBudget`, and `NetworkPolicy` isolating worker pods.

---

## 9. Step-by-Step Implementation Roadmap (Milestones M0–M5)

- **Milestone M0 — Contracts, Migrations & Local Compose (Days 1–2):**
  - Author `openapi.yaml`, JSON event schemas, reversible SQL migrations (`0001_init_schema.{up,down}.sql`), Apache-2.0 `LICENSE`, and `docker-compose.yml` (`pgvector:pg17`, PgBouncer, Redpanda, Azurite, OTel, Jaeger, Prometheus, Grafana).
  - *Verify:* `docker compose up -d`, test migrations cleanly up and down, inspect `EXPLAIN ANALYZE` on tenant-scoped HNSW queries.
- **Milestone M1 — Go Ingest API, Idempotency & Outbox Relay (Days 3–6):**
  - Build Go `ingest-api` (`POST /v1/documents`, `GET /v1/documents/{id}`, `POST /v1/search`), Azurite/Blob streaming adapter, Transactional Outbox writer, and `relay` via `franz-go` (plus `azservicebus` adapter).
  - *Verify:* `go test -race ./...`; duplicate `Idempotency-Key` returns existing document without a second outbox row; Redpanda topic receives `document.uploaded.v1`.
- **Milestone M2 — Python AI Extraction Worker & DLQ (Days 7–10):**
  - Build `ai-worker` async consumer, PDF/Markdown extraction, Pydantic structured extractor (with retries + circuit breaker), batch embeddings, bulk `pgvector halfvec` upsert, and DLQ poison routing.
  - *Verify:* End-to-end upload -> `PENDING -> INDEXED` lifecycle + malformed file reliably isolates into DLQ with `status=FAILED`.
- **Milestone M3 — OpenTelemetry Stitching & Multi-Tenant Security Tests (Days 11–12):**
  - Propagate W3C `traceparent` in broker message headers; add Prometheus metrics + Grafana dashboard JSON; write strict cross-tenant isolation integration tests.
  - *Verify:* One continuous distributed trace in Jaeger spanning Go HTTP -> Redpanda -> Python Worker -> Postgres; cross-tenant search test returns 0 rows.
- **Milestone M4 — Helm + KEDA Autoscale in `kind` + `k6` Spike Test (Days 13–15):**
  - Install KEDA into local `kind` cluster via Helm; deploy `stratum` chart; run `loadtests/ingest_spike.js`.
  - *Verify:* Observe `kubectl get pods -w` scaling `ai-worker` up under `k6` queue lag and back down once drained.
- **Milestone M5 — Azure Terraform Validation & Live Smoke Option (Days 16–18):**
  - Author `infra/terraform/azure/` modules with AKS OIDC + Workload Identity; run `terraform fmt -check`, `terraform validate`, `tflint`, and optional short live smoke deploy -> destroy.
  - *Verify:* Zero static secrets anywhere in cluster manifests; clean `terraform validate` / `helm lint` CI run.

---

## 10. Open-Source Release & Benchmark Verification Checklist

Publish only metrics directly observed from `k6`, `kind`/AKS, and Jaeger runs before tagging `v0.1.0`:
- [ ] **Community Files:** `LICENSE` (Apache-2.0), `CONTRIBUTING.md`, `SECURITY.md`, OpenAPI 3.1 contract, and 1-command `docker compose up` quickstart verified on a clean clone.
- [ ] **`k6` + KEDA Scaling Proof:** Measured `POST /v1/documents` p95 latency under a 50-client spike, broker lag drain curve, and `kubectl get pods` scale-out/scale-in logs.
- [ ] **End-to-End Distributed Trace:** Jaeger screenshot capturing one trace spanning `go-ingest-api -> broker -> python-ai-worker -> pgvector`.
- [ ] **DLQ & Idempotency Verification:** Integration test logs proving duplicate `Idempotency-Key` protection and poison-pill isolation into the DLQ.
- [ ] **IaC & Security Audit:** Clean `terraform validate`, `helm lint`, and `trivy` scan outputs confirming zero static credentials in manifests.
