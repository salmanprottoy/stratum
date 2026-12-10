# 32: Dead-letter admin and retention

**What to build:** A `stratum-dlq` command that lists and replays Kafka dead-letter events, plus time-based retention for published outbox rows and the DLQ topic.

**Blocked by:** 31

**Status:** done

**Verification:** `tests/test_dlq.py` covers decoding, the table, cursor parsing, page notes, skip reasons and paged replay loops. `test_repository.py` covers the tenant-scoped `requeue`, the new unpublished outbox row and the INDEXED guard. `test_retry_e2e.py` puts a real message on the DLQ, lists it, replays it through `DeadLetterAdmin`, asserts `PENDING` and one unpublished outbox row, then publishes that row and indexes it with the real worker. A second E2E test seeds 120 dead letters: the first page returns 100 with a cursor, the tail page returns 20, replay reaches all 120, every document is PENDING with exactly one outbox row, and a second `replay_all` reports 120 skips and adds no rows. The Go outbox suite checks the prune cutoff against real PostgreSQL; the relay unit test checks the startup prune; the config test checks `OUTBOX_RETENTION`. On 2026-12-10: `make check` passed 83 tests with 12 skipped; uncached `make test-integration` passed every Go package, 7 repository tests and 5 E2E tests. The 120-event E2E lists 100 + 20, replays the tail document with `replay_document` (one outbox row, PENDING), replays the other 119 with `replay_all`, finds 120 PENDING documents and 120 unique outbox rows, then a second `replay_all` reports 120 skips and adds none. `make dlq-list LIMIT=2` showed `showing 2 of at least 10; continue with --after 0:2`, and `AFTER=0:2` showed the next page; a page-size-2 complete dry run walked all 10 events (`would requeue 3; skipped 7`); a page-size-2 replay with `TIMEOUT=0.001` printed the incomplete warning and cursor and exited nonzero. `rpk topic describe` showed `retention.ms=2592000000`; `pg_indexes` showed `idx_outbox_published_at`; `terraform fmt -check` passed.

- [x] `stratum-dlq list` shows the document ID, error code and attempt of each DLQ event.
- [x] `stratum-dlq replay --document <id>` resets a FAILED document to PENDING and queues its outbox event in one transaction.
- [x] A list page prints its cursor and the number shown, so a partial list is visible.
- [x] `replay --all` walks every page, and `--document` replays a tail event past the first page.
- [x] A timed-out read is reported as incomplete and exits nonzero, so it cannot look like an empty DLQ.
- [x] Replay skips an event whose document is not FAILED (for example PENDING, INDEXED or missing).
- [x] Published outbox rows older than `OUTBOX_RETENTION` are deleted; unpublished and recent rows are kept.
- [x] The Kafka DLQ topic keeps messages for 30 days by default.
- [x] `make check` and `make test-integration` are green.

The admin command supports the Kafka backend. A native Service Bus DLQ stays in the Azure portal or Service Bus Explorer; this is recorded in the README and ADR-005.
