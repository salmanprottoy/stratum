# 49: Fence AI worker state writes with claim ownership tokens

**What to build:** Add a monotonic claim token/epoch (or fencing UUID) on
`documents` so a superseded AI worker cannot overwrite a newer claim, tenant
retry (`POST /v1/documents/{id}/retry`), or operator replay when transitioning
a document to `FAILED`, `PENDING`, or `INDEXED` (including chunk replacement).

**Blocked by:** 45

**Status:** done

**Merged:** PR #36 (`9c982a1`)

**Context:** Identified by CodeRabbit on PR #31 (`feat/45-document-list-retry`).
The existing row lock in `RetryDocumentWithOutbox` protects enqueue atomicity,
not subsequent processing ownership. If a worker outlives its lease and a
successor or tenant retry resets the document, the stale worker's unfenced
`UPDATE` can still mark the row `FAILED` or replace indexed chunks.

**Acceptance criteria:**

- [x] Reversible migration adds a claim-ownership column on `documents`
      (non-blocking / safe for active deployments): `migrations/0006_document_claim_token.{up,down}.sql` (metadata-only nullable `UUID` add).
- [x] `claim()` in the Python worker issues a fresh claim token and returns it
      to the pipeline; `complete()`, `mark_failed()`, and lease release/reset
      require `WHERE tenant_id = $1 AND id = $2 AND claim_token = $3` (and
      `status = 'PROCESSING'`). `WorkerLoop` also passes `final_attempt` so
      exhausted retries fail fenced directly instead of releasing first.
      Mid-flight deleted documents (`document_not_found`) dead-letter without
      a fenced `fail()` update.
- [x] `RetryDocumentWithOutbox` (Go) and `requeue` / `requeue_stale` (Python)
      clear `claim_token` so any in-flight stale worker write is rejected as a
      no-op without mutating chunks or document status.
- [x] Regression tests (PostgreSQL integration + worker unit tests) reproduce
      the stale-worker-after-retry race and prove the stale write is ignored.
- [x] `make check` and CI `integration` pass (`make check`: Go `-race`,
      Python 207 passed / 32 skipped, retrieval 18 OK, guardrails 471 OK;
      PR #36 CI `51953112232` + CodeQL: 15/15 `SUCCESS`, `integration` 6m20s).
