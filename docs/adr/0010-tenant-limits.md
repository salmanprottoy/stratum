# ADR-010: Shared per-tenant limits in PostgreSQL

**Status:** Accepted

## Context

Multiple API replicas serve each tenant, and worker replicas run in parallel.
In-memory counters would let a tenant exceed a limit by hitting several
replicas or by restarting a pod. A rate limit, upload quota and monthly AI
spend cap must hold across the fleet and must survive restarts.

The limits also need to work without adding a new infrastructure dependency.
The deployment already requires PostgreSQL for documents, chunks and the
outbox.

## Decision

Keep all limit state in PostgreSQL.

- **Request rate limit:** a fixed window per tenant. The window start is
  `now.Truncate(window)`. One `INSERT ... ON CONFLICT` statement increments the
  count when the window is current and under the limit, resets it for a new
  window, or returns no row when the limit is reached. The API maps a denial to
  `429 rate_limited` with `Retry-After` and `RateLimit-*` headers.
- **Upload quota:** count documents and sum `byte_size` inside the upload
  transaction. When a quota is enabled, lock the tenant row with
  `SELECT ... FOR UPDATE` so concurrent uploads for one tenant cannot both pass
  the count check. A replay of an existing idempotency key still returns the
  existing document. Delete frees quota because it deletes the row.
- **AI spend:** a monthly ledger in integer microdollars keyed by tenant and
  UTC month. Paid calls atomically reserve a conservative estimate under the
  cap before calling the provider, then settle to the provider's reported token
  usage (never more than the reservation). A provider error releases the
  reservation; a permanent provider error keeps it charged. The worker fails a
  document with `ai_spend_cap_exceeded`; search returns `429` with the same
  code.

Pricing is configured per million tokens for embeddings and LLM input/output.
Fake providers use zero price. Limits use deployment-wide defaults; per-tenant
overrides are future work.

## Consequences

- All replicas share counters and ledger rows, and restarts do not reset them.
- Each API request adds one small Postgres write for the rate limit. Each
  upload and paid call adds a transaction; uploads already use one.
- A fixed window can allow a burst at a window boundary. It is simple and
  deterministic; a sliding window or token bucket is future work if needed.
- A crash after reservation can leave the conservative estimate charged until
  the month ends. This may reject work early but cannot overspend.
- The ledger grows one row per tenant per active month. Cleanup is future work.
- Tests can inject the clock for the window and month boundary without
  changing the database schema.
