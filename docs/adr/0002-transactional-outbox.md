# ADR-002: Transactional outbox

**Status:** Accepted

## Context

Publishing to a broker after a database commit is a distributed dual write. A
crash between the two leaves an event missing while the row exists, or the
reverse.

## Decision

Insert `documents` and `outbox_events` in one PostgreSQL transaction. A separate
relay locks unpublished rows with `FOR UPDATE SKIP LOCKED`, publishes them,
then sets `published_at` in the same transaction.

## Consequences

- Delivery is at-least-once. Consumers must be idempotent.
- Relay latency is one poll interval (200–500 ms locally), negligible next to
  extraction.
- A crash after publish and before commit republishes the batch. That is
  expected; duplicates are cheaper than lost documents.
- The outbox retains published rows for audit. The relay deletes rows whose
  `published_at` is older than `OUTBOX_RETENTION` (default 30 days). Unpublished
  rows are never deleted.
