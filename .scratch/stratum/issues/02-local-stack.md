# 02: Local stack

**What to build:** `make up` starts Postgres/pgvector 17, PgBouncer, Redpanda and Azurite with health checks.

**Blocked by:** None (can start immediately)

**Status:** done

**Verification:** Verified live on 2026-12-09: `docker compose config` passes and Postgres, PgBouncer, Redpanda, Azurite, API, relay and worker started and carried the smoke upload. The app services use traffic, not a compose healthcheck, to prove health.

- [x] `docker compose config` passes; the API, relay and worker containers become healthy. — verified by the live stack; app health was proven by traffic.
- [x] `make check` is green.
