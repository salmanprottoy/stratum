# 43: Service Bus native dead-letter listing and replay in stratum-dlq

**What to build:** Add Service Bus native dead-letter listing and replay to the
`stratum-dlq` tool with emulator tests, because Azure deployments cannot replay
failed documents from the Kafka-only tool.

**Blocked by:** 28, 32

**Status:** done

**Acceptance criteria:**

- [x] `AdminSettings` accepts `BROKER_BACKEND=servicebus` with
      `SERVICEBUS_FQDN` and `SERVICEBUS_QUEUE`; production auth stays
      `DefaultAzureCredential` with no static secret setting.
- [x] `stratum-dlq list` peeks the native Service Bus dead-letter queue without
      locking or removing messages, shows the sequence number, document ID,
      error reason, attempt and time, supports `--limit`, `--after <sequence>`,
      `--timeout` and `--json`, and prints a cursor when more messages remain.
- [x] `stratum-dlq replay --all` and `--document <id>` receive native dead
      letters, requeue `FAILED` documents through the existing atomic outbox
      transaction, complete only replayed messages, and leave skipped,
      invalid or failed messages in the dead-letter queue for follow-up.
- [x] `--dry-run` peeks only and does not query the database or settle
      messages; replay exits nonzero on database failures.
- [x] Emulator tests cover paging, replay all/document, skip and invalid
      retention, dry run and a real PostgreSQL requeue with `PENDING` plus one
      unpublished outbox row; unit tests cover settings, sequence cursors,
      decoding, formatting and fake-client replay behavior.
- [x] `make check`, `make test-servicebus` and `make test-integration` are
      green; README, ADR-005, runbook, tenant-limits doc and `docs/mvp.md` no
      longer say `stratum-dlq` is Kafka-only.

**Verification:** On 2026-12-22 `make check` passed (172 Python tests passed,
27 skipped; 18 retrieval tests; 434 guardrail tests), `make test-servicebus`
passed (33 tests including the real PostgreSQL/outbox replay and locked-message
incomplete-scan emulator regression), `make test-integration` passed (Go
integration tests plus 5 worker retry end-to-end tests), and
`check_deploy_workflow.py`, `check_deploy_safety.py`,
`check_private_access.py` and `check_backup_restore.py` passed. A live Azure
Service Bus namespace was not tested (ticket 34).

**Merged:** PR #29 (`ffc2ada`) on 2026-12-26; CI `integration` (incl. Service
Bus emulator DLQ tests), `drill`, all other CI jobs, and `CodeQL` passed.
