# 15: Chunking

**What to build:** A deterministic sentence-aware chunker with configurable size and overlap.

**Blocked by:** 13

**Status:** done-unverified

**Verification:** The chunker tests cover the size bound, overlap, determinism, a hard split and invalid parameters. They are example-based; there is no generated property test.

- [ ] Property tests prove the size bound, the overlap and determinism. — not met: example-based tests only.
- [x] `make check` is green.
