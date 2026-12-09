# 10: Outbox relay

**What to build:** The relay locks unpublished rows with SKIP LOCKED, publishes them, marks them published, and keeps them pending on failure.

**Blocked by:** 03, 07

**Status:** done

**Verification:** Unit tests cover success, publish failure and an empty batch; a real-Postgres test drains two rows; the live relay published the event and set `published_at`.

- [x] Unit tests cover success, publish failure and an empty batch. — verified.
- [x] `make check` is green.
