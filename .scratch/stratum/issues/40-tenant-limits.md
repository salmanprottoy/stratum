# 40: Per-tenant rate limits, upload quotas and AI spend caps

**What to build:** Enforce shared per-tenant limits across API and worker replicas: a request rate limit, document and byte upload quotas, and a monthly AI spend cap with clear 429 responses and worker failure codes.

**Blocked by:** 07, 09, 16, 19, 30

**Status:** done

**Verification:** Tests were written before the implementation and failed first: Go tests failed with undefined limit types and fields (`app.RateLimiter`, `domain.UploadQuota`, config and HTTP fields) and the Python suite failed with `ModuleNotFoundError: No module named 'stratum_worker.spend'`. The API uses PostgreSQL so all replicas share the same rate-limit window and quota check. The worker and API share the AI spend ledger.

On 2026-12-19:
- `make check` passed after review fixes and audit refinements: `go vet`, `go test -race ./...`, 147 pytest passed (21 skipped), 18 retrieval tests and 145 CI guardrail tests.
- `helm lint` (kind values), `helm template` (AKS and kind), `scripts/ci/check_aks_render.py`, `scripts/ci/check_observability.py` and `docker compose config` passed.
- `make test-integration` was not run: the Docker daemon was unavailable on this host. `go test -tags=integration -run '^$' ./...` compiled the integration tests successfully. The CI integration job passed on review commit `8ea81b5` (run 50516002640) and runs the new store and repository tests against PostgreSQL, including the quota-full replay case, first-reservation spend caps, stale rate-window protection, the zero-budget pipeline path and cap-failed document reclaim.
- Review pass 1: OpenAPI 429 responses use one shared component with rate-limit headers; Helm scopes API and worker limit env vars to those deployments; relay ignores invalid API-only limit env vars; worker spend control is centralized; the quota-full concurrent replay branch has store and app tests.
- Review pass 2: checked the first monthly reservation against the cap in the Go and Python stores; stopped an older rate window from resetting a newer count; kept reservations on permanent embedding errors and settled transient failures with detached context; accumulated provider retry usage and retained conservative charges when usage is unknown; aligned Go USD rounding with the worker half-up rule; made token cost overflow-safe; documented the authentication boundary for unauthenticated traffic.
- Review pass 3: addressed fresh CodeRabbit findings: search now reserves for the OpenAI retry budget; transport and body-read failures preserve conservative charges; unexpected provider exceptions keep reservations; non-finite and partial provider usage falls back to conservative accounting; USD parsing uses exact half-up rounding; rate-limit reset excludes store latency; cap-failed documents can be reclaimed after budget recovery; documented zero-budget/zero-price behavior, Helm upgrade application and rollout/rollback limits.
- Audit refinements: added a named retry-embedder interface, overflow-safe retry reservation multiplication, and a shared `AI_SPEND_CAP_EXCEEDED` constant for the worker pipeline and reclaim query.

PR #25 was merged into `main` on 2026-12-19 (`e2f076f`); every acceptance check ran and passed locally or in CI.

- [x] A tenant gets `429 rate_limited` with `Retry-After` and rate-limit headers after the configured request limit; other tenants are unaffected and the window resets.
- [x] A new upload gets `429 upload_quota_exceeded` when the tenant reaches its document or stored-byte quota; an idempotent replay still returns 200 and deleting a document frees quota. Other tenants are unaffected.
- [x] Worker AI calls reserve against the tenant's monthly spend cap; reserved spend is settled to actual token usage, a cap failure marks the document `FAILED` with `ai_spend_cap_exceeded` without calling the provider, and provider failures release the reservation for a `TransientError` with no usage, settle to reported usage when known (unless conservative charging is required), or retain the full reservation on permanent, unexpected, or unknown-usage errors (lines 16–17 above).
- [x] API search embedding reserves and settles against the same cap and returns `429 ai_spend_cap_exceeded` when the cap is reached.
- [x] Configuration, OpenAPI, Helm values, compose defaults and operator docs describe the defaults and codes.
- [x] `make check` is green.
- [x] Integration tests are green in the CI integration job (PostgreSQL store and repository suites, Service Bus contract and retry e2e); `make test-integration` was not run locally because Docker was unavailable.

Limits use configured defaults for every tenant. Per-tenant overrides are future work. Spend is recorded in microdollars for the UTC calendar month; a worker crash after a reservation can leave the conservative reservation charged until the month ends, which never allows overspend.
