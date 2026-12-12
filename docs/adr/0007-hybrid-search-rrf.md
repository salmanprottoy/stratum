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
- Add two small calibrated bonuses on top of RRF: `0.005` for a vector rank-1
  vote, and `0.010` for a text rank-1 vote when the text top document has no
  vector support in the vector top 10 chunks. The first keeps a support-only
  text hit from displacing the vector top answer; the second keeps an
  unsupported text top from being buried by vector-supported support chunks.
- Normalize text queries to English lexemes OR-ed together with an all-term
  `plainto_tsquery` rank boost, and remove stop words. Build the OR query with
  `to_tsquery('simple', ...)` so already-stemmed lexemes are not stemmed a
  second time. Dotted identifiers such as `documents.uploaded.v1.retry` also
  contribute their dot-split lexemes and use `ts_rank` with a count boost on
  the final action segment. Every segment must be at least two letters or
  digits, so abbreviations such as `M.Sc` take the ordinary ranking path.
  Sentences, decimals, version numbers and IP addresses keep the cover-density
  rank.
- For vector retrieval, set `hnsw.iterative_scan = strict_order` and
  `hnsw.ef_search = 100` inside a transaction, but only when
  `current_setting('hnsw.iterative_scan', true)` is not null. pgvector < 0.8
  ignores the setting instead of failing.
- Candidate depth is `limit * 4`, clamped to 20..200.

## Consequences

- Fusion is unit-testable without a database, and each arm is SQL that can be
  `EXPLAIN ANALYZE`d.
- The bonuses and the dotted-action boost are empirical on a 30-query gold set
  over a 20-document corpus. Recheck them when the embedding model or corpus
  changes. Document-level fusion without the bonuses was measured and rejected;
  see `docs/benchmarks/2026-12-11-retrieval-quality.md`.
- Iterative scans cost more latency but keep recall for small tenants. The
  trade-off is measured, not assumed.
- The response is chunk-centric. Document grouping is a client concern in
  v0.1.0.
