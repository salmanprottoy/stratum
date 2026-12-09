# 19: Hybrid search

**What to build:** POST /v1/search fuses full-text and vector hits with RRF, scoped to one tenant, with iterative scans when available.

**Blocked by:** 17

**Status:** done

**Verification:** Unit tests cover fusion and integration tests cover both arms and the tenant filter; the live search returned vector rank 1 and text rank 1.

- [x] Unit tests cover fusion; integration tests cover both arms and the tenant filter. — verified live.
- [x] `make check` is green.
