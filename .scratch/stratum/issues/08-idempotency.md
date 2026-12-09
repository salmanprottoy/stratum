# 08: Idempotent uploads

**What to build:** A repeated Idempotency-Key returns 200 with the original document and no new work; different bytes return 422; a lost unique race replays the winner and deletes the orphan blob.

**Blocked by:** 07

**Status:** ready-for-agent

- [ ] Tests cover the normal replay, the conflict and the concurrent-race compensation.
- [ ] The acceptance test failed first, then passed; `make check` is green.
