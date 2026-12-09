# 20: Isolation and recall suite

**What to build:** Automated tests prove cross-tenant reads and searches return nothing, including a small tenant among many.

**Blocked by:** 09, 19

**Status:** done-unverified

**Verification:** Integration tests prove cross-tenant reads and searches return nothing. A live second tenant got 404 for the first tenant's document and 0 results for its search; `TestSearchIsTenantScoped` and `TestSearchThroughPgBouncer` cover the store path. There is still no small-tenant-among-many recall test and no guard that fails when a query loses its tenant predicate.

- [ ] The suite fails if any query loses its tenant_id predicate. — not met: no small-tenant recall test or missing-predicate guard.
- [x] `make check` is green.
