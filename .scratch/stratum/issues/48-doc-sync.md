# 48: Sync documentation, authorship rules and parked-scope status

**What to update:** Bring repository documentation, domain context and
contribution rules in line with delivered behavior without touching code,
`infra/`, `.github/` or `contracts/`.

**Blocked by:** 45

**Status:** done

**Scope:**

1. `AGENTS.md` and `CONTRIBUTING.md`: add the explicit commit authorship rule
   that commits and PR merge messages are authored solely by the repo owner
   (`Salman Prottoy <salman.prottoy@gmail.com>`) with no `Co-Authored-By`,
   `Generated with`, or other AI/tool trailers.
2. `docs/tenant-limits.md`: update the API NetworkPolicy default
   (`networkPolicy.apiIngressCidrs: []`, with `values-aks.yaml` allowing TCP
   8080 only from the AGC subnet CIDR), AGC WAF (`Microsoft_DefaultRuleSet` 2.1
   in Prevention mode, no rate-limit rule), the `auth_overloaded` concurrency
   gate (4 concurrent API-key lookups per replica, 2 s wait, `429
   auth_overloaded`, `Retry-After: 1`, `auth_overloaded_total`,
   `AuthOverloadedHigh`), and tenant `POST /v1/documents/{id}/retry`.
3. `README.md` and `docs/mvp.md`: move kind/KEDA (ticket 25) and retrieval
   quality tuning/baseline (ticket 35) from parked to done with ticket and
   benchmark evidence. State accurately that ticket 34 (live Azure verification)
   remains open and gated on Azure credentials, and reflect that tickets 46 and
   47 (PR #32 and PR #33) have merged.
4. `CONTEXT.md` and `docs/adr/0010-tenant-limits.md`: reconcile the narrow
   `ai_spend_cap_exceeded` worker reclaim exception alongside operator
   `stratum-dlq replay` and tenant `POST /v1/documents/{id}/retry`, and align
   ADR-010's unauthenticated-traffic consequences with `auth_overloaded`,
   `apiIngressCidrs: []` and AGC WAF DRS 2.1.
5. `docs/benchmarks/2026-12-11-retrieval-quality.md`: keep all measured
   numbers unchanged and place the post-baseline text-search fix disclaimer
   prominently near the top of the report.

**Acceptance criteria:**

- [x] `AGENTS.md` and `CONTRIBUTING.md` document the sole commit authorship
      rule with no `Co-Authored-By` or AI-generator trailers.
- [x] `docs/tenant-limits.md` matches the default `apiIngressCidrs: []`
      NetworkPolicy, AGC WAF DRS 2.1 (no rate-limit rule), `auth_overloaded`
      gate and `POST /v1/documents/{id}/retry`.
- [x] `README.md` and `docs/mvp.md` mark tickets 25 and 35 done with cited
      evidence, keep ticket 34 open/gated on Azure credentials, and note
      tickets 46 and 47 as merged (PR #32 and PR #33).
- [x] `CONTEXT.md` and `docs/adr/0010-tenant-limits.md` reconcile the narrow
      `ai_spend_cap_exceeded` worker reclaim exception and tenant retry path.
- [x] `docs/benchmarks/2026-12-11-retrieval-quality.md` prominently highlights
      the post-baseline disclaimer without altering benchmark numbers.
- [x] `make test-guardrails`, CI doc guardrail scripts and `make check` pass.

**Verification:** 2026-12-26 on `docs/48-doc-sync` (branched from
`feat/45-document-list-retry` at `869a929`):

- `git diff --check`: clean.
- `make test-guardrails`: 459 tests OK (6.479s).
- CI guardrail scripts (`check_private_access.py`, `check_backup_restore.py`,
  `check_observability.py`, `check_deploy_workflow.py`,
  `check_deploy_safety.py`, `check_terraform_policy.py`): all passed.
- `go vet ./...` and `go test -race ./...`: passed (all packages ok).
- `make test-py` (`uv run pytest -q`): 172 passed, 28 skipped (8.38s), after
  installing dev extras in the worktree venv with
  `uv sync --frozen --project services/ai-worker --extra dev`.
- `make test-retrieval`: 18 tests OK (0.048s).

**Merged:** PR #34 (`ca5c6f0`) on 2026-12-26; 15/15 CI checks and `CodeQL`
passed.
