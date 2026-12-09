# 03: Schema and migration

**What to build:** Migration 0001 creates tenants, API keys, documents, chunks, outbox, indexes and the updated_at trigger; down reverts it.

**Blocked by:** 01, 02

**Status:** done

**Verification:** Verified against Postgres 17 on 2026-12-09: the integration suite passes the migration up -> down -> up test.

- [x] `make test-integration` passes the up -> down -> up test. — verified.
- [x] `make check` is green.
