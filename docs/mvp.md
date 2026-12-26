# MVP scope

**Status:** complete. Every acceptance box is ticked.

## Goal

One tenant can upload a document, wait for it to be indexed, and find it with
hybrid search. The service is safe for more than one tenant and can recover
from a failed document.

## In scope

1. **Tenant auth.** An API key maps to one tenant. Missing, unknown and
   cross-tenant access is rejected.
2. **Upload.** PDF, plain text and Markdown up to 32 MiB. The file goes to blob
   storage. The document and its outbox event commit in one transaction.
3. **Idempotency.** The same key and bytes return the first document. The same
   key with different bytes is rejected.
4. **Status.** `GET /v1/documents/{id}` returns `PENDING`, `PROCESSING`,
   `INDEXED` or `FAILED`, with a stable error code on failure.
5. **Indexing.** The worker extracts text, chunks with overlap, embeds, writes
   chunks and sets `INDEXED` in one transaction. A duplicate delivery replaces
   the chunk set, never duplicates it.
6. **Search.** `POST /v1/search` fuses full-text and vector hits with
   Reciprocal Rank Fusion (RRF) and returns tenant-scoped chunks, best first.
7. **Failure path.** A permanent error marks the document `FAILED` and moves
   its event to the dead-letter queue (DLQ). A transient error retries with
   backoff, then does the same after three attempts.
8. **Operations.** Health and readiness endpoints, metrics, one trace across
   the API, relay and worker, and the local compose stack. An always-on
   sweeper next to the relay returns expired `PROCESSING` leases to `PENDING`
   with a new outbox event.
9. **Delete.** A tenant can delete its own document. `DELETE
   /v1/documents/{id}` removes the document row, its chunks and its blob;
   outbox events remain. The row stays if the blob delete fails, so the client
   can retry.
10. **Quality gate.** `make check`, `make test-integration` and `make smoke`
   pass. The GitHub `smoke` job is green.

## Acceptance criteria

Tick a box only when a test or a recorded run proves it.

- [x] A new tenant gets a key from the seed command and uploads a text file.
      Live run 2026-12-09: tenant `mvp-1796838123` seeded with a generated key;
      upload returned `202`.
- [x] Upload returns `202`; one document row, one outbox row and one blob exist.
      Live run: one `documents` row, one `outbox_events` row (document ID at
      `payload.payload.document_id`), one Azurite blob at
      `az://documents/1a8b145d-17fd-4080-9736-9e5879c7c848/184edf08-4f2c-4789-8bfb-af4016c7d77d/text.txt`.
- [x] The document reaches `INDEXED` within 60 seconds with the fake provider.
      Live run: `INDEXED` in 1 second.
- [x] Search for a phrase from the file returns its chunk with limit 5.
      Live run: unique references for text, PDF and Markdown each returned the
      matching document with `limit: 5`; `make smoke` also passed.
- [x] The same idempotency key returns `200` and the same document ID. Different
      bytes return `422`. Live run: replay `200` with the same ID; changed bytes
      `422`.
- [x] A second tenant gets `404` for the first tenant's document and no results
      for its search. Live run: `404` with problem+json and 0 search results;
      `TestSearchIsTenantScoped` and `TestSearchThroughPgBouncer` cover the store
      path.
- [x] A valid PDF and a Markdown file each reach `INDEXED` and are searchable.
      Live run: both indexed and returned by their unique reference;
      `test_extracts_text_from_a_valid_pdf` covers extraction.
- [x] A malformed PDF ends `FAILED` with `pdf_parse_failed`, and its event is in
      the DLQ without retries. Live run: status and error code matched, and the
      document ID was in `documents.uploaded.v1.dlq`;
      `test_malformed_pdf_fails_without_retry_and_goes_to_dlq` asserts no retry.
- [x] A non-UUID document ID returns `400` with `problem+json`. Live run and
      `TestGetDocumentRejectsMalformedID`.
- [x] A transient failure retries three times, then ends `FAILED` and in the
      DLQ. A failure that recovers ends `INDEXED`.
      `test_transient_failure_exhausts_retries_and_goes_to_dlq` asserts three
      blob calls, retry attempts 2 and 3, and a DLQ message on attempt 3.
      `test_transient_blob_failure_retries_to_indexed` ends `INDEXED` on attempt 2.
- [x] A duplicate event does not duplicate chunks. The recovery E2E test sends
      the same event again after indexing and asserts the chunk count is
      unchanged; the repository `complete` path replaces the chunk set.
- [x] Missing and unknown keys return `401`. Live run; `TestUploadRequiresAnAPIKey`
      and `TestUnknownAPIKeyReturns401`.
- [x] A tenant can delete its own document. `DELETE /v1/documents/{id}` returns
      `204`; the row, chunks and blob are gone; the outbox row remains. A second
      delete returns `404`; a real second tenant gets `404`; a malformed ID
      returns `400`; a missing key returns `401`.

      Live run 2026-12-09 on the merged `main`:
      - Owner document `8f2ccf42-4d0c-4d54-b806-d9674be7336c`: `204`, then
        `404`; row/chunk/blob counts `1/1/1` -> `0/0/1`; blob count `0`;
        malformed ID `400`; missing key `401`.
      - Owner document `060b8058-8061-4feb-aaca-6e2e06e81b57` (tenant
        `1beba8c5-9d66-4b5e-b5cb-a85bc3a05a52`): the demo tenant's delete
        returned `404`; the owner's delete returned `204`; after counts
        `0/0/1`.

      Tests: `TestDeleteRemovesDocumentAndBlob`,
      `TestDeleteMissingDocumentReturnsNotFound`,
      `TestDeleteIsTenantScoped`,
      `TestDeleteKeepsTheRowWhenTheBlobDeleteFails`,
      `TestDeleteKeepsTheRowWhenTheRowDeleteFails`,
      `TestDeleteSucceedsWhenTheBlobIsAlreadyGone`,
      `TestDeleteDocumentRemovesRowAndBlob`,
      `TestDeleteDocumentIsTenantScoped`,
      `TestDeleteDocumentRejectsMalformedID`,
      `TestDeleteDocumentRequiresAPIKey`,
      `TestDeleteDocumentRemovesChunksAndKeepsOutbox`.
- [x] An expired `PROCESSING` lease is returned to `PENDING` with one outbox
      event; a live lease is left alone. `test_requeue_stale_resets_expired_processing_and_queues_one_event`
      passes against real PostgreSQL.
- [x] `make check`, `make test-integration` and `make smoke` pass. On 2026-12-10:
      `make check` passed 96 tests with 15 skipped; `make test-integration` passed
      all Go integration packages, 10 repository tests and 5 E2E tests;
      `make smoke` passed with the relay sweeper in the local stack.
- [x] The GitHub `smoke` job is green on `main`. Run `48367100982`, job
      `148528918907`, passed on 2026-12-09. The integration job found that its
      retry step did not create the test database; the step now runs
      `make test-e2e`.
- [x] One trace in Jaeger has the upload, outbox publish and worker spans.
      `make smoke` found `POST /v1/documents`, `outbox.publish` and
      `document.process` in one trace.
- [x] No secret is in the repository. A `git grep` scan found no cloud access
      key, private key or API secret. The only credentials are the public
      Azurite emulator key and the documented local demo API key.

## Release

Stratum `v0.1.0` is a source-only release:
[GitHub release](https://github.com/salmanprottoy/stratum/releases/tag/v0.1.0).
It does not publish container images or deploy Azure resources. The
[release notes](releases/v0.1.0-notes.md) and
[checklist](releases/v0.1.0-checklist.md) record the verification. The k6
numbers are a pre-release baseline, not a release measurement.

## Parked after MVP

Do not start these until the acceptance criteria pass. Use the existing ticket,
or create one if none exists. Do not add them to an MVP pull request.

Some of these assets already exist on `main`; the parked item is the rollout or
the verification, not a rebuild.

- **Product:** key rotation and revocation; per-tenant limit overrides;
  `document.indexed.v1` event and webhooks.
- **Reliability:** live Azure backup and restore drill. The automated local
  PostgreSQL, Blob and Terraform state drill is in
  [`deploy/backup-restore-drill.md`](deploy/backup-restore-drill.md) (ticket
  42); the live run is recorded in ticket 34. Outbox and DLQ retention, the
  `stratum-dlq` replay command for Kafka and native Service Bus dead letters,
  and stale-lease recovery are done (tickets 32, 33 and 43).
- **Quality:** 50-client k6 spike with p95, error rate and queue drain (done
  in ticket 26, rollout and tuning remain parked); live OpenAI embeddings and
  extraction check (the monthly AI spend cap is implemented in ticket 40); OCR,
  malware scanning and PII redaction. Search relevance tuning and the
  evaluation harness are done (ticket 35; baseline recorded in
  [`benchmarks/2026-12-11-retrieval-quality.md`](benchmarks/2026-12-11-retrieval-quality.md)
  with hybrid Hit@1 90.0%, MRR@10 0.950, nDCG@10 0.857—see its note on
  post-baseline text-search fixes).
- **Deployment:** Helm install and kind/KEDA scale run are done (ticket 25:
  2026-12-15 run scaled workers 1→5→1 across 42,559 k6 iterations with 0.00%
  failed requests). Terraform plan and apply, live Service Bus and AKS
  deployment remain open and gated on Azure credentials (ticket 34); HA and
  multi-region remain parked. Pre-cloud backend and AKS preflight hardening are
  landed in tickets 46 and 47 (PR #32 and PR #33). The AKS and Service
  Bus plan is in [`deploy/aks-servicebus-runbook.md`](deploy/aks-servicebus-runbook.md);
  it has not been run.
- **Observability:** dashboard review, SLO/edge alert tuning and alert receiver ownership.

The 50-client k6 spike has run and is recorded in
`docs/benchmarks/2026-12-09-k6-spike.md`; its rollout and tuning remain parked.

Ticket 30 called the delete endpoint a post-MVP follow-up. The user explicitly
brought it into MVP scope on 2026-12-09; the ticket and this scope now match.
Ticket 33 brings stale-lease recovery into MVP scope on 2026-12-10. Ticket 45
adds cursor-paginated document listing and tenant retry for `FAILED` documents.

## Rules

- One ticket per branch and pull request.
- A failing test comes before the code. Follow `CONTRIBUTING.md`.
- Every document and chunk query filters by `tenant_id`.
- No co-author trailer in any commit.
- Ask before commit and push.
