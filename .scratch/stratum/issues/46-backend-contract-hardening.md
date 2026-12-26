# 46 — Backend and contract hardening

**Status:** done
**Depends on:** 45-document-list-retry

## Context

A pre-release review identified edge-case contract mismatches, error
classification gaps, unbounded blob buffering, unnecessary runtime env
requirements, and an unused lock-renewal gap across `ingest-api`, `ai-worker`,
and `contracts/openapi.yaml`.

## Scope

1. `services/ingest-api/internal/app/documents.go`: reject filenames longer
   than 512 UTF-8 runes with `domain.ErrInvalid` (`400`) before uploading the
   blob or writing an invalid `document.uploaded.v1` event that would strand
   the document in `PENDING`.
2. `services/ingest-api/internal/httpapi/search.go` and
   `internal/app/search.go`: decode `limit` as `*int` so explicit
   `{"limit": 0}` returns `400` (matching `openapi.yaml` `minimum: 1`), while
   omitted `limit` defaults to `10`.
3. `services/ingest-api/internal/httpapi/documents.go`: log 500 errors in
   `writeUploadError` and release temporary multipart files with
   `r.MultipartForm.RemoveAll()` when `r.MultipartForm != nil`.
4. `services/ingest-api/internal/app/search.go`, `internal/domain/domain.go`,
   and `internal/embed/embed.go`: remove the concrete `internal/embed` import
   from `internal/app/search.go` by matching `domain.ErrProviderPermanent` and
   `domain.ErrProviderUnknownUsage` via `errors.Is`.
5. `services/ingest-api/internal/config/config.go` and `cmd/api/main.go`: add
   `config.LoadAPI()` so `cmd/api` starts without unused broker env vars, while
   keeping `config.Load()` unchanged for backward compatibility.
6. `services/ai-worker/src/stratum_worker/repository.py`: in `requeue_stale`,
   omit `"traceparent"` when `None` (instead of serializing `null`) and insert
   the generated `event["event_id"]` UUID as `outbox_events.id`. Keep
   `requeue()` generating a fresh `outbox_events.id` in PostgreSQL and leaving
   the caller-supplied payload untouched so DLQ replays do not collide with
   the retained 30-day outbox primary key (and existing `test_repository.py`
   assertions stay intact). Add a stdlib schema-validation unit test in
   `tests/test_events.py` verifying `requeue_stale` envelopes against
   `contracts/events/document_uploaded.v1.json`.
7. `services/ai-worker/src/stratum_worker/providers.py`: in `OpenAIEmbedder`
   and `OpenAIMetadataExtractor`, classify `httpx.HTTPStatusError` with
   `400 <= status < 500` (except `408` and `429`) as `PermanentError` without
   retrying or tripping the extraction circuit breaker.
8. `services/ai-worker/src/stratum_worker/consumer.py`: in `ServiceBusBroker`,
   create and close `AutoLockRenewer` sized to `claim_lease_seconds` (600s >
   queue `lock_duration=PT5M`), register each received message before yielding
   the delivery, and honor transient retry `delay` before calling
   `abandon_message`.
9. `services/ai-worker/src/stratum_worker/blobs.py`: validate that the blob
   URI container matches the configured `blob_container` and enforce
   `max_bytes` incrementally via `download.chunks()` instead of buffering via
   `readall()`.
10. `services/ai-worker/src/stratum_worker/sweeper.py`, `config.py`, and
    `pyproject.toml`: add Postgres-only `SweeperSettings` (no broker or storage
    env vars required) and register the `stratum-sweeper` console script.
11. `contracts/openapi.yaml`: add `400` and `500` responses to
    `GET /v1/documents/{id}`, document `BearerAuth` (`Authorization: Bearer`)
    across `/v1/*` routes, add optional `X-Correlation-ID` on
    `POST /v1/documents/{id}/retry`, and align `POST /v1/documents`
    buffered-upload and `GET /readyz` database-check descriptions with code.

## Non-goals

- Changes under `infra/`, `.github/`, or `docs/`.
- New external dependencies (`tests/test_events.py` validates the event schema
  using Python stdlib).

## Acceptance criteria

- Every new regression test failed before the corresponding production change
  and passes afterwards.
- `make check` is green (`go vet`, `go test -race ./...`, `uv run pytest -q`,
  retrieval tests, and CI guardrail tests).

**Merged:** PR #32 (`a5d6fd0`) on 2026-12-26; 15/15 CI checks passed (incl.
`integration`, `drill`, `smoke`, and `CodeQL`).
