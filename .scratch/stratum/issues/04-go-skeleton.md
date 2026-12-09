# 04: Go service skeleton

**What to build:** The API answers /healthz and /readyz, logs JSON, returns problem+json errors and owns a pgx pool.

**Blocked by:** 01, 02

**Status:** ready-for-agent

- [ ] Handler tests cover health, readiness failure and the error shape; `go vet` is clean.
- [ ] The acceptance test failed first, then passed; `make check` is green.
