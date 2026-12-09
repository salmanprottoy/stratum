# ADR-007: Hybrid search is RRF over two tenant-filtered arms

**Status:** Accepted

## Context

The plan requires hybrid search but does not define fusion. `pgvector` applies
the `tenant_id` filter after the HNSW index scan, so a large tenant can crowd
out a small tenant's candidates and return fewer than `k` rows.

## Decision

- Run two ranked queries, both with `WHERE tenant_id = $1`:
  full-text (`ts_rank_cd` on the generated `search_vector`) and vector
  (`embedding <=> $query`).
- Fuse in Go with Reciprocal Rank Fusion: `score = Σ 1/(60 + rank)`. Keep each
  arm's rank in the response so a client can explain a hit.
- For vector retrieval, set `hnsw.iterative_scan = strict_order` and
  `hnsw.ef_search = 100` inside a transaction, but only when
  `current_setting('hnsw.iterative_scan', true)` is not null. pgvector < 0.8
  ignores the setting instead of failing.
- Candidate depth is `limit * 4`, clamped to 20..200.

## Consequences

- Fusion is unit-testable without a database, and each arm is SQL that can be
  `EXPLAIN ANALYZE`d.
- Iterative scans cost more latency but keep recall for small tenants. The
  trade-off is measured, not assumed.
- The response is chunk-centric. Document grouping is a client concern in
  v0.1.0.
