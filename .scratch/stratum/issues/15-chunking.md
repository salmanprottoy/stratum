# 15: Chunking

**What to build:** A deterministic sentence-aware chunker with configurable size and overlap.

**Blocked by:** 13

**Status:** done

**Verification:** The chunker tests cover the size bound, overlap, determinism, a hard split and invalid parameters with fixed examples. `tests/test_chunker.py` now also generates 100 seeded sentence-based documents per property: every chunk stays within `max_chars`, adjacent chunks share at least one word and indices stay sequential, and repeated splits of the same text are equal. No new dependency was added; generation uses the standard-library `random` module with a fixed seed. `make check` is green. PR #4 was squash-merged into `main` on 2026-12-12 (`05797a9`), and every acceptance check ran and passed.

- [x] Property tests prove the size bound, the overlap and determinism.
- [x] `make check` is green.
