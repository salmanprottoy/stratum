# 08: Idempotent uploads

**What to build:** A repeated Idempotency-Key returns 200 with the original document and no new work; different bytes return 422; a lost unique race replays the winner and deletes the orphan blob.

**Blocked by:** 07

**Status:** done

**Verification:** The live replay returned 200 with the same ID and `replayed: true`; tests cover the conflict and the unique-race compensation. The race test simulates the unique violation; no parallel HTTP test ran against Postgres.

- [x] Tests cover the normal replay, the conflict and the concurrent-race compensation. — verified live; the race path is unit-tested only.
- [x] `make check` is green.
