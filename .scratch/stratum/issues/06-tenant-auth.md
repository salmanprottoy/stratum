# 06: Tenant authentication

**What to build:** An API key resolves to exactly one tenant; missing or unknown keys get 401; cross-tenant reads get 404.

**Blocked by:** 03, 04

**Status:** ready-for-agent

- [ ] Tests cover key hashing, unknown key, missing key and a cross-tenant GET.
- [ ] The acceptance test failed first, then passed; `make check` is green.
