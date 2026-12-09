# 13: Python worker skeleton

**What to build:** The worker consumes an event and moves the document from PENDING to PROCESSING, then acknowledges a duplicate.

**Blocked by:** 12

**Status:** done

**Verification:** The live worker claimed the document and reached INDEXED; repository tests cover duplicate completion.

- [x] An end-to-end test reaches PROCESSING and a redelivery is skipped. — verified live.
- [x] `make check` is green.
