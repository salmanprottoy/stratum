# Tenant limits

Stratum enforces three shared per-tenant limits: request rate, upload quota and
monthly AI spend. All state lives in PostgreSQL so every API and worker replica
sees the same counters. The limits use deployment-wide defaults for every
tenant; per-tenant overrides are future work.

## Request rate limit

Every authenticated `/v1` request counts against a fixed window per tenant.
The API answers with `429` and `problem+json` code `rate_limited` when the
window is full:

```json
{
  "status": 429,
  "code": "rate_limited",
  "title": "Rate limit exceeded",
  "detail": "The tenant has exceeded its request rate limit. Retry later."
}
```

The response includes:

- `Retry-After`: seconds until the window resets.
- `RateLimit-Limit`: requests allowed per window.
- `RateLimit-Remaining`: requests left in the current window.
- `RateLimit-Reset`: seconds until the window resets.

The window start is `floor(now / window)` in UTC, so a burst can span two
adjacent windows. At most `RATE_LIMIT_REQUESTS` requests succeed in each
window per tenant. Other tenants have independent counters. Set
`RATE_LIMIT_REQUESTS=0` to disable the limit. The stored window only moves
forward: a delayed request from an older window does not reset a newer count
and is rejected with `429`.

The limiter runs after API-key authentication. Requests with a missing or
invalid key receive `401` before tenant resolution, so they do not count
against a tenant window. The chart's default API NetworkPolicy allows TCP
8080 from any source. If untrusted workloads share the cluster, restrict that
ingress rule to trusted namespaces or add a gateway rate limit before the API
to bound unauthenticated traffic.

The state is in `tenant_rate_limit_state`. Counts update with one atomic
`INSERT ... ON CONFLICT` statement.

## Upload quota

An upload counts against the tenant's stored bytes and document count at commit
time. The store locks the tenant row, sums existing `documents`, and rejects the
insert with `domain.ErrUploadQuota` before writing the document or outbox row.
The API returns `429` with code `upload_quota_exceeded`:

```json
{
  "status": 429,
  "code": "upload_quota_exceeded",
  "title": "Upload quota exceeded",
  "detail": "The tenant has reached its configured upload quota."
}
```

- `TENANT_MAX_DOCUMENTS` limits document rows. `0` disables this check.
- `TENANT_MAX_STORAGE_BYTES` limits the sum of `documents.byte_size`. `0`
  disables this check.
- The checks are separate; either one can reject the upload.
- A concurrent idempotent replay returns the winning document with `200` even
  when the quota is full. Different bytes with a reused key still return `422`.
- Deleting a document removes its row and frees both count and bytes.
- Other tenants have independent quotas.

The blob is written before the database transaction. A quota rejection is
followed by the normal best-effort compensating blob delete, so a rejected
upload leaves no document row or outbox event. If that compensating delete also
fails, an unreachable orphan blob can remain, the same caveat as any failed
insert in `SECURITY.md`.

## AI spend cap

The API and worker share `tenant_ai_spend`, keyed by tenant and UTC calendar
month. Values are integer microdollars (`1 USD = 1,000,000` microdollars).
Token costs round up to the next whole microdollar with
`ceil(tokens * price_micros_per_million / 1,000,000)`, where
`price_micros_per_million` is the configured USD-per-million price multiplied
by 1,000,000 and rounded half up to a whole microdollar.

Before a paid provider call, the caller reserves a conservative estimate with
an atomic `ON CONFLICT DO UPDATE ... WHERE spent + estimated <= budget`. The
initial reservation for a month is checked against the cap too. If the first
reservation is greater than the remaining cap, including any positive
reservation when the cap is `0`, no ledger row is inserted. A rejected
reservation never calls the provider.

- **API search** (`POST /v1/search` vector or hybrid): reserves the query byte
  length as an input-token estimate, then settles to the provider's reported
  usage when available. The actual charge is capped at the reservation. If the
  cap is reached, search returns `429` with code `ai_spend_cap_exceeded`. Text
  mode and a zero embedding price do not touch the ledger.
- **Worker indexing**: reserves the chunk bytes (text embedding) and
  `system prompt + up to 12,000 user characters + max output tokens` (metadata
  extraction), multiplied by the provider retry count. After the call it settles
  to reported token usage, or keeps the reservation when the provider reports no
  usage. The actual charge is capped at the reservation.
- **Provider failures**: a transient failure releases the reservation when no
  paid attempt happened, or settles it to reported or accumulated token usage
  when an earlier attempt was billed. If a paid attempt has unknown usage, the
  reservation stays charged. A permanent provider error keeps the reservation
  charged because the provider may already have billed the request. If the cap
  is reached before a call, the worker marks the document `FAILED` with
  `ai_spend_cap_exceeded` and dead-letters the event without calling the
  provider.
- **Crash safety**: a worker crash after reserving but before settling can leave
  the reservation charged until the month ends. This may reject some work
  early, but it never allows overspend.
- **Fake providers**: local and test fake providers have a zero price and do
  not touch the ledger. When a provider is `openai`, its configured price
  applies to that provider's calls.

The ledger resets naturally at the start of the next UTC month: the period key
is the first day of the month, so a new month starts at zero. Old rows are not
deleted automatically.

## Configuration

| Variable | Default | Used by | Notes |
|---|---|---|---|
| `RATE_LIMIT_REQUESTS` | `600` | API | Requests per tenant window; `0` disables |
| `RATE_LIMIT_WINDOW` | `1m` | API | Positive Go duration |
| `TENANT_MAX_DOCUMENTS` | `1000` | API | Document rows per tenant; `0` disables |
| `TENANT_MAX_STORAGE_BYTES` | `1073741824` | API | Stored bytes per tenant (`1 GiB`); `0` disables |
| `AI_MONTHLY_BUDGET_USD` | `10` | API, worker | USD per tenant per UTC month; `0` blocks paid calls |
| `EMBEDDING_PRICE_PER_MILLION_TOKENS` | `0.02` | API, worker | USD per million embedding input tokens |
| `LLM_INPUT_PRICE_PER_MILLION_TOKENS` | `0.15` | worker | USD per million extraction input tokens |
| `LLM_OUTPUT_PRICE_PER_MILLION_TOKENS` | `0.60` | worker | USD per million extraction output tokens |
| `LLM_MAX_OUTPUT_TOKENS` | `500` | worker | Sent as `max_tokens` and used in the reservation |

The API validates the rate, quota and embedding spend settings at startup. The
worker validates the spend settings at startup. Invalid or negative values
fail startup. Prices and the monthly budget accept decimal USD strings.

The API and worker share `tenant_ai_spend`, so configure both with the same
`AI_MONTHLY_BUDGET_USD` and `EMBEDDING_PRICE_PER_MILLION_TOKENS`. The Helm
chart sets both from one `limits` block. Different overrides in a custom
deployment make each service enforce a different cap or price on the same
ledger rows.

The Helm chart exposes the same settings under `limits` in `values.yaml` with
finite production defaults. `values-kind.yaml` disables the request and upload
limits so the local k6 spike can exceed them. `infra/docker-compose.yml` does
the same for local smoke and load runs. The chart defaults stay finite for AKS.
Change the values or environment variables and restart the API and worker to
apply new limits.

## Schema

Migration `0004_tenant_limits` adds:

- `tenant_rate_limit_state(tenant_id, window_start, request_count, updated_at)`
  with `tenant_id` as the primary key and a foreign key to `tenants`.
- `tenant_ai_spend(tenant_id, period_start, spent_microdollars, updated_at)`
  with `(tenant_id, period_start)` as the primary key and a foreign key to
  `tenants`.

Both tables cascade on tenant delete. The down migration drops both tables.

## Tests

- `internal/app/limits_test.go`, `documents_test.go`, `search_test.go`,
  `spend_test.go`: fixed window behavior, stale-window protection, quota errors,
  idempotent replay, spend settlement, permanent-error retention, cost rounding
  and overflow safety.
- `internal/httpapi/http_test.go`: `429` problem bodies and rate-limit headers.
- `internal/config/config_test.go`: limit defaults, overrides, USD rounding and
  validation.
- `internal/embed/embed_test.go`: provider token usage parsing and permanent
  versus transient error classification.
- `internal/store/integration_test.go`: atomic rate counters, stale-window
  protection, tenant-locked quotas, idempotency, delete freeing quota, first
  and concurrent spend reservations against the cap.
- `services/ai-worker/tests/test_spend.py`, `test_pipeline.py`,
  `test_providers.py`, `test_config.py`: pricing, config, usage accumulation,
  reservation/settlement/release and cap failure codes.
- `services/ai-worker/tests/test_repository.py`: concurrent spend reservations
  and the zero-budget pipeline path against PostgreSQL.
