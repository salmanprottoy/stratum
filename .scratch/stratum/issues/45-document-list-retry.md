# 45: Paginated document list and tenant retry endpoint

**What to build:** Add `GET /v1/documents` with tenant-scoped cursor pagination
and an optional status filter, plus `POST /v1/documents/{id}/retry` for a
tenant's `FAILED` documents. Update the OpenAPI contract and tests.

**Blocked by:** 07, 09, 30

**Status:** ready-for-human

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
- Not run: full `make test-integration`, worker E2E, and a live API curl smoke
  test against a rebuilt compose stack.
