# 10: Outbox relay

**What to build:** The relay locks unpublished rows with SKIP LOCKED, publishes them, marks them published, and keeps them pending on failure.

**Blocked by:** 03, 07

**Status:** ready-for-agent

- [ ] Unit tests cover success, publish failure and an empty batch.
- [ ] The acceptance test failed first, then passed; `make check` is green.
