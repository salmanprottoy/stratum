# ADR-006: Idempotency by unique constraint, blob compensated on failure

**Status:** Accepted

## Context

A check-then-insert is racy: two parallel uploads with the same key both pass the
`SELECT`. The blob must be written before the commit, so a failed insert can
leave an orphan.

## Decision

1. Compute the SHA-256 of the body and look up `(tenant_id, idempotency_key)`.
   Same key and same checksum: return the row with `200`.
2. Same key and a different checksum: return `422`.
3. Insert under the unique constraint. On `23505`, treat it as a replay: delete
   the blob just written, read the winner and return it.
4. On any other insert failure, delete the blob (best effort) and return 500.

## Consequences

- Concurrent duplicates produce one document row and one event.
- The normal failure path leaves no orphan. A process crash between the blob
  write and the commit still can. The blob is unreachable without a row, and a
  sweeper is the planned fix.
- The body is read into memory up to `MAX_UPLOAD_BYTES` to compute the checksum
  before the write. Streaming with a tee is future work.
- A client that reuses a key after a partial failure gets the winner's state,
  not a second extraction.
