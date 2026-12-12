# 35: Retrieval quality tuning and evaluation harness

**What to build:** Improve text ranking and hybrid fusion on the 30-query gold set, and add a repeatable, model-agnostic retrieval evaluation harness.

**Blocked by:** 19

**Status:** ready-for-human

**Verification:** `make check` passed on 2026-12-13: `go vet`, `go test -race ./...` (app, broker, config, contract, embed, httpapi, outbox and store packages green), 96 Python tests with 15 skipped, and 13 retrieval harness tests. The baseline report `docs/benchmarks/2026-12-11-retrieval-quality.md` records a run on the 30-query `stratum-docs-v1` gold set: hybrid Hit@1 90.0%, nDCG@10 0.857 and MRR@10 0.950, at least as good as the better single arm on every aggregate metric. A rejected document-level-fusion trial and all per-query regressions are recorded in the report and in `loadtests/retrieval/experiments/`. Unit tests `TestFuseKeepsVectorTopHitAhead`, `TestFuseKeepsUnsupportedTextTop`, `TestFuseWeakSupportTextTopBeatsVectorTop`, `TestFuseDoesNotBoostSupportedTextTop` and `TestTextDottedAction` cover the fusion bonuses and dotted-identifier parser. `TestSearchTextFindsNaturalLanguageQuestion` and `TestSearchTextRanksDottedAction` cover the SQL text-search path. On 2026-12-12, once Docker was available, `make test-integration` passed end to end (Go integration packages, Python repository tests and the worker E2E container). The store package ran with `-v`: `TestSearchTextFindsNaturalLanguageQuestion`, `TestSearchTextRanksDottedAction` and `TestSearchTextMatchesStemmedLexeme` all passed with no skips. To satisfy the test-first finding from CodeRabbit, the fix was temporarily reverted to `to_tsquery('english', ...)` and `TestSearchTextMatchesStemmedLexeme` failed with `stemmed lexeme top hit = [], want the agreeing chunk`; restoring `to_tsquery('simple', ...)` made it pass. The full integration suite must run with `-p 1` because the migration tests share one database. All acceptance checks pass; this ticket awaits the pull request merge, after which its status becomes `done`.

- [x] Full-text search normalizes English lexemes, ORs terms, boosts all-term matches, removes stop words and matches dotted identifiers such as `documents.uploaded.v1.retry` through their dot-split lexemes.
- [x] Dotted queries rank with `ts_rank` plus a count boost on the final action segment; sentences, decimals, version numbers, IP addresses and abbreviations keep the cover-density rank.
- [x] RRF keeps the vector rank-1 hit ahead of a text-only support hit, and keeps an unsupported text rank-1 hit ahead of vector-supported chunks.
- [x] The retrieval harness scores text, vector and hybrid modes at document level with Hit@1/3/10, MRR@10, nDCG@10 and latency, and ships a gold set, scorer and Ollama embedding proxy.
- [x] A baseline report records aggregate metrics, per-query regressions, a rejected alternative and next steps.
- [x] `make check` is green.
- [x] `make test-integration` is green.

The `0.005` and `0.010` fusion bonuses and the `0.01` dotted-action count boost are calibrated on this 30-query gold set and must be rechecked when the model or corpus changes. The corpus is Stratum's own documentation and has only 20 documents, so Hit@10 is saturated.
