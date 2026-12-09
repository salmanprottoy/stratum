# 17: Chunk persistence and INDEXED

**What to build:** The worker writes chunks and metadata and sets INDEXED in one transaction; a redelivery replaces, never duplicates, the chunk set.

**Blocked by:** 14, 15, 16

**Status:** done

**Verification:** The live stack wrote chunks and set INDEXED; tests cover redelivery replacement.

- [x] Tests cover the happy path and the redelivery replacement. — verified live.
- [x] `make check` is green.
