# 45: Paginated document list and tenant retry endpoint

**What to build:** Add `GET /v1/documents` with tenant-scoped cursor pagination
and an optional status filter, plus `POST /v1/documents/{id}/retry` for a
tenant's `FAILED` documents. Update the OpenAPI contract and tests.

**Blocked by:** 07, 09, 30

**Status:** done

**API contract:**

- `GET /v1/documents` accepts optional `status` (`PENDING`, `PROCESSING`,
  `INDEXED`, `FAILED`), `limit` (1 to 100, default 20) and opaque `cursor`.
  It returns `{ "documents": [...], "next_cursor": "<cursor>|null" }`, newest
  first by `(created_at, id)` descending. `next_cursor` is null on the last
  page. Invalid query values return `400` with `invalid_request`.
- `POST /v1/documents/{id}/retry` returns `202` with
  `{ "document_id": "...", "status": "PENDING" }` for a `FAILED` document owned
  by the calling tenant. In one transaction it clears `error_code` and the
  processing lease, returns the document to `PENDING` and inserts a new
  `document.uploaded.v1` outbox event with the document payload, correlation ID
  and trace context. A missing or cross-tenant document returns `404`; a
  document that is not `FAILED` returns `409` with `document_not_failed`.

**Acceptance criteria:**

- [x] `GET /v1/documents` lists only the calling tenant's documents in stable
      newest-first order, supports `status`, `limit` and cursor pagination, and
      never repeats or skips a row across pages.
- [x] `POST /v1/documents/{id}/retry` is tenant-scoped, accepts only `FAILED`
      documents, returns `202` with `PENDING`, and queues exactly one new
      outbox event atomically with the state change.
- [x] Non-`FAILED` documents return `409 document_not_failed`; missing and
      cross-tenant documents return `404`; malformed IDs return `400`; missing
      or invalid API keys return `401`.
- [x] `contracts/openapi.yaml` documents both endpoints, schemas, parameters
      and responses, and contract tests validate them.
- [x] App, HTTP, PostgreSQL store integration and migration/index tests cover
      pagination, tenant isolation, retry state transitions and atomic rollback.
- [x] README, CONTEXT and parked-scope docs match the delivered behavior.
- [x] `make check` passes, and focused PostgreSQL integration tests pass when
      the local compose database is available.

**Verification:** 2026-12-22 on `feat/45-document-list-retry`:

- Tests failed first for the missing list/retry methods, query types, retry
  fields and OpenAPI paths, then passed after implementation.
- `make check` passed: Go vet and `go test -race ./...`, AI worker 172 passed
  and 27 skipped, retrieval 18 tests, guardrail 459 tests.
- PostgreSQL integration tests passed against the local compose database with
  `-race -p 1`: `internal/store` full package, the new PostgreSQL-backed HTTP
  handler test `TestDocumentListAndRetryThroughHTTPAndStore` in
  `internal/httpapi`, and `internal/migrate` `TestUpDownUpIsReversible`.
- Cursor status binding, shared upload-event helper, status schema reuse and
  the replacing document-list indexes were checked by the app, contract and
  migration tests.
- Guardrail scripts `check_deploy_workflow.py`, `check_deploy_safety.py`,
  `check_private_access.py`, `check_backup_restore.py` and
  `check_terraform_policy.py` passed. `git diff --check` passed.
- `make test-integration` passed: Go integration suites (`-race -count=1 -p 1
  -tags=integration ./...`) including broker, outbox, HTTP API, migration and
  store packages; Python `tests/test_repository.py` and
  `tests/test_servicebus_emulator.py` (22 passed); compose `worker-test`
  retry end-to-end suite (5 passed).
- `make test-e2e` passed: the compose `worker-test` suite ran against local
  PostgreSQL and Redpanda with in-process fake blob storage/providers (5
  passed).
- Live retry pipeline verified on a rebuilt compose stack with real `api`,
  `relay`, `worker`, `migrate`, `seed`, PostgreSQL, Redpanda and Azurite:
  uploaded a valid text document (`af9a2fbe-95d9-4e38-909b-967630599301`) and
  waited for `INDEXED`; staged it as `FAILED` with
  `error_code=blob_unavailable` and removed its chunk; called
  `POST /v1/documents/{id}/retry`, which returned `202` and `PENDING`; the new
  `document.uploaded.v1` outbox row (`0bc0e147-88e1-41b7-84b1-3a5b39b2c372`,
  correlation `retry-proof-retryref179797337984392`) was published by the
  relay and processed by the worker from Azurite. The document returned to
  `INDEXED` with `error_code` cleared, its chunk restored with the original
  reference, and hybrid search returned the document.
- `make check` passed after verification: Go vet and `go test -race ./...`,
  AI worker 172 passed and 27 skipped, retrieval 18 tests, guardrail 459
  tests.
- Follow-up: `services/ai-worker/tests/test_retry_api_e2e.py` adds the
  automated API-to-relay-to-worker retry test. It runs in the existing
  `worker-test` image through `make test-e2e` and `make test-integration`. The
  test image builds the Go API and relay binaries, and the target starts
  Azurite. The test stages a valid document as `FAILED` and removes its chunks,
  calls `POST /v1/documents/{id}/retry`, waits for the relay to publish the new
  outbox event, and asserts the real worker process restores `INDEXED`, chunks
  and search.
- On 2026-12-22, after starting Docker Desktop, `make test-e2e` passed against
  real PostgreSQL, Redpanda, Azurite, the built API and relay binaries and the
  worker process: `6 passed in 12.30s`. That ran the five existing worker
  retry E2E tests plus
  `test_retry_endpoint_reindexes_failed_document_through_api_relay_and_worker`.
  `make test-integration` also passed against the same Docker daemon: all Go
  integration packages, Python `tests/test_repository.py` and
  `tests/test_servicebus_emulator.py` (22 passed), and `worker-test`
  (6 passed in 12.50s, including the new API-retry test).
  `make check` also passed (Go vet and race tests; AI worker 172 passed, 28
  skipped; retrieval 18; guardrails 459), and Compose config validated.
- A malformed document cannot succeed on retry with the same blob, so both
  the live proof above and the automated test stage the `FAILED` state with a
  valid blob.

**Merged:** PR #31 (`6704f4d`) on 2026-12-26; 15/15 CI checks passed (incl.
`CodeQL`, concurrent migration `0005` on real PostgreSQL via
`-- migrate:no-transaction`, and automated API-relay-worker retry E2E using
`stratum-seed`).

**Follow-up:** CodeRabbit on PR #31 noted pre-existing unfenced worker writes
after a superseded claim (a stale worker could mark a document `FAILED` or
overwrite chunks after a tenant retry is accepted). Tracked as a separate
cross-cutting ticket spanning schema, Go API, and Python worker.
