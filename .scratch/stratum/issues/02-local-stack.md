# 02: Local stack

**What to build:** `make up` starts Postgres/pgvector 17, PgBouncer, Redpanda and Azurite with health checks.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

- [ ] `docker compose config` passes; the API, relay and worker containers become healthy.
- [ ] The acceptance test failed first, then passed; `make check` is green.
