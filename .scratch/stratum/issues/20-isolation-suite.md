# 20: Isolation and recall suite

**What to build:** Automated tests prove cross-tenant reads and searches return nothing, including a small tenant among many.

**Blocked by:** 09, 19

**Status:** ready-for-agent

- [ ] The suite fails if any query loses its tenant_id predicate.
- [ ] The acceptance test failed first, then passed; `make check` is green.
