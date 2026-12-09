# 03: Schema and migration

**What to build:** Migration 0001 creates tenants, API keys, documents, chunks, outbox, indexes and the updated_at trigger; down reverts it.

**Blocked by:** 01, 02

**Status:** ready-for-agent

- [ ] `make test-integration` passes the up -> down -> up test.
- [ ] The acceptance test failed first, then passed; `make check` is green.
