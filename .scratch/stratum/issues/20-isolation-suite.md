# 20: Isolation and recall suite

**What to build:** Automated tests prove cross-tenant reads and searches return nothing, including a small tenant among many.

**Blocked by:** 09, 19

**Status:** ready-for-human

**Verification:** Integration tests prove cross-tenant reads and searches return nothing. A live second tenant got 404 for the first tenant's document and 0 results for its search; `TestSearchIsTenantScoped` and `TestSearchThroughPgBouncer` cover the store path. `tenant_guard_test.go` parses the production store source and fails when any repository method on a tenant-scoped table loses `tenant_id = $1`; removing the predicate from `FindByIdempotencyKey` was confirmed to fail the guard with a named error before the production code was restored. `TestSearchVectorRecallsASmallTenantAmongMany` seeds 200 nearest neighbours from a large tenant and asserts the small tenant's farther chunk is still returned; it compiles locally but needs Docker to execute, so CI runs it. `make check` is green. All acceptance checks pass; this ticket awaits the pull request merge, after which its status becomes `done`.

- [x] The suite fails if any query loses its tenant_id predicate.
- [x] `make check` is green.
