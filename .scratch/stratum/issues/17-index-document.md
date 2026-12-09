# 17: Chunk persistence and INDEXED

**What to build:** The worker writes chunks and metadata and sets INDEXED in one transaction; a redelivery replaces, never duplicates, the chunk set.

**Blocked by:** 14, 15, 16

**Status:** ready-for-agent

- [ ] Tests cover the happy path and the redelivery replacement.
- [ ] The acceptance test failed first, then passed; `make check` is green.
