# 13: Python worker skeleton

**What to build:** The worker consumes an event and moves the document from PENDING to PROCESSING, then acknowledges a duplicate.

**Blocked by:** 12

**Status:** ready-for-agent

- [ ] An end-to-end test reaches PROCESSING and a redelivery is skipped.
- [ ] The acceptance test failed first, then passed; `make check` is green.
