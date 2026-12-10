# 33: Stale lease sweeper

**What to build:** An always-on sweeper process that returns expired `PROCESSING` documents to `PENDING` and queues one new outbox event, with a regression test against real PostgreSQL.

**Blocked by:** 17, 31

**Status:** done

**Verification:** `test_requeue_stale_resets_expired_processing_and_queues_one_event` runs against real PostgreSQL. It seeds an expired `PROCESSING` document, a fresh one, a `PENDING` one, an `INDEXED` one and a `FAILED` one. One sweep resets only the expired row, inserts one unpublished `document.uploaded.v1` outbox event with the original blob fields, and a second sweep adds nothing. `test_requeue_stale_skips_a_row_locked_by_another_sweeper` proves `SKIP LOCKED` behavior. `test_sweeper_runs_until_cancelled`, `test_sweeper_keeps_running_after_a_database_error` and `test_entrypoint_starts_and_closes_the_repository` cover the task loop and process entrypoint. The sweeper runs as a sidecar next to the relay, so KEDA can scale workers to zero; compose runs it as a separate service. Migration `0003_stale_lease_index` adds a partial index for the sweep query; `pg_indexes` showed `idx_documents_processing_lease`. `helm lint` and `helm template` with `values-aks.yaml` rendered the relay `sweeper` sidecar, the relay workload-identity label, relay/worker egress to Service Bus port 5671, and `nodeSelector` on every deployment and job; the rendered relay also has `OUTBOX_RETENTION=720h`. On 2026-12-10, `make check` passed 96 tests with 15 skipped, and uncached `make test-integration` passed all Go packages, 10 repository tests and 5 E2E tests.

- [x] Expired `PROCESSING` documents return to `PENDING` with `processing_started_at` cleared.
- [x] A fresh `PROCESSING` lease, a `PENDING` document, an `INDEXED` document and a `FAILED` document are left alone.
- [x] The reset and one new outbox event commit in one transaction.
- [x] A second sweep does not duplicate the event.
- [x] Several replicas can sweep at once without taking the same row.
- [x] The always-on sweeper task runs until cancelled and handles a failed sweep.
- [x] `make check` and `make test-integration` are green.
