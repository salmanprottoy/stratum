# 19: Hybrid search

**What to build:** POST /v1/search fuses full-text and vector hits with RRF, scoped to one tenant, with iterative scans when available.

**Blocked by:** 17

**Status:** ready-for-agent

- [ ] Unit tests cover fusion; integration tests cover both arms and the tenant filter.
- [ ] The acceptance test failed first, then passed; `make check` is green.
