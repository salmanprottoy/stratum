# 47: AKS preflight hardening

**What to build:** Harden the AKS Terraform, Helm chart, deploy workflow, CI,
bootstrap script, and observability target checks before the first live Azure
deployment:

1. Terraform (`infra/terraform/azure/main.tf`):
   - Grant the KEDA workload identity `Azure Service Bus Data Owner` on
     `azurerm_servicebus_queue.documents` for `azure-servicebus` scaler
     management metrics.
   - Enable built-in PgBouncer (`pgbouncer.enabled = "true"`) on
     `azurerm_postgresql_flexible_server.main`.
   - Enable `blob_properties` on `azurerm_storage_account.main` with
     `versioning_enabled = true`, 30-day blob soft delete, and 30-day container
     soft delete.
2. PgBouncer runtime vs direct migration URLs:
   - `scripts/ci/render_aks_values.py` routes runtime `database.url` to port
     `6432` and sets `database.directUrl` to port `5432`.
   - `infra/helm/stratum/templates/networkpolicy.yaml` allows TCP `6432` and
     `5432` egress.
3. `services/ingest-api/cmd/seed/main.go`:
   - Fall back to `SEED_API_KEY` when `-key` is empty (backward-compatible).
4. Helm templates (`infra/helm/stratum/templates/`):
   - `migrate-job.yaml`: load `DATABASE_URL` from a `pre-install,pre-upgrade`
     hook Secret (weight `-10`, deleted on hook success/before recreation) via
     `secretKeyRef` using `database.directUrl` falling back to `database.url`;
     add resource requests/limits and a matching hook `NetworkPolicy`.
   - `seed-job.yaml`: pass `SEED_API_KEY` via `secretKeyRef` from a dedicated
     `post-install,post-upgrade` hook Secret (`<fullname>-seed-env`, weight `0`,
     deleted on hook success/before recreation) instead of a plaintext `-key`
     CLI argument or shared `<fullname>-env` Secret; add resource
     requests/limits and a `NetworkPolicy`.
   - `deployment-api.yaml`, `deployment-relay.yaml`, `deployment-worker.yaml`:
     mount writable `/tmp` `emptyDir` volumes (for `readOnlyRootFilesystem: true`)
     and add `checksum/secret` pod template annotations.
5. `scripts/ci/bootstrap_azure_oidc.sh`:
   - Support optional `aks` environment configuration for `API_HOSTNAME`,
     `ACME_EMAIL`, `ENABLE_EDGE_DIAGNOSTICS` (variables) and `ALERT_WEBHOOK_URL`
     (environment secret).
6. `.github/workflows/deploy.yml`:
   - Harden `Verify ingress` to wait for and assert `Gateway` `Programmed=True`,
     `Certificate` `Ready=True`, and `WebApplicationFirewallPolicy`
     `Accepted=True` with bounded waits and diagnostics, while preserving the
     existing bounded `kubectl get` checks.
7. `.github/workflows/ci.yml`:
   - Run `make test-retrieval` in the `python` CI job.
8. `scripts/ci/check_prometheus_targets.py`:
   - Assert healthy `cert-manager` (`9402`) and `otel-collector` (`8889`) targets
     alongside `api-metrics` and `relay-metrics`.
9. Update affected guardrail scripts and tests test-first.

**Blocked by:** 44

**Status:** done-unverified

**Acceptance criteria:**

- [x] Terraform grants `Azure Service Bus Data Owner` to KEDA on
      `azurerm_servicebus_queue.documents`, enables `pgbouncer.enabled = "true"`,
      and enables blob versioning plus 30-day blob and container soft delete on
      `azurerm_storage_account.main`.
- [x] `render_aks_values.py` emits `database.url` on port `6432` and
      `database.directUrl` on port `5432`; `NetworkPolicy` allows TCP `6432` and
      `5432` egress.
- [x] `cmd/seed` resolves API key from `-key`, then `SEED_API_KEY`, then random
      key generation, covered by unit tests.
- [x] `migrate-job.yaml` and `seed-job.yaml` use `secretKeyRef` (no plaintext
      `DATABASE_URL` `env.value` or `-key` CLI argument), set resource
      requests/limits, and have hook-appropriate `NetworkPolicy` resources.
- [x] `deployment-api.yaml`, `deployment-relay.yaml`, and
      `deployment-worker.yaml` mount writable `/tmp` `emptyDir` volumes on all
      containers and include `checksum/secret` pod annotations.
- [x] `bootstrap_azure_oidc.sh` validates and configures optional `API_HOSTNAME`,
      `ACME_EMAIL`, `ENABLE_EDGE_DIAGNOSTICS`, and `ALERT_WEBHOOK_URL`
      (secret) on the `aks` GitHub environment.
- [x] `deploy.yml` `Verify ingress` waits for and asserts `Gateway`
      `Programmed=True`, `Certificate` `Ready=True`, and
      `WebApplicationFirewallPolicy` `Accepted=True` with bounded waits and
      diagnostics.
- [x] `ci.yml` runs `make test-retrieval` in the `python` job.
- [x] `check_prometheus_targets.py` requires healthy `cert-manager` (`9402`) and
      `otel-collector` (`8889`) targets alongside API and relay metrics targets.
- [x] `make check`, `make test-guardrails`, `helm lint` (both charts),
      `helm template` + guardrail checks, and `terraform fmt -check -recursive
      infra/terraform/azure` pass. Live Azure behavior remains unverified
      locally.

**Verification:** 2026-12-26 on `feat/47-aks-preflight-hardening`:

- `make check` passed: `go vet ./...`, `go test -race ./...` (including new
  `cmd/seed` tests), AI worker `pytest -q` (172 passed, 27 skipped), retrieval
  (18 tests OK), guardrails (471 tests OK).
- `bash -n scripts/ci/bootstrap_azure_oidc.sh` passed.
- `terraform fmt -check -recursive infra/terraform/azure` passed.
- `helm lint` passed for both `infra/helm/stratum` (kind values) and
  `infra/observability` (namespace `observability`).
- `helm template` renders passed for AKS (`database.url` on `6432`,
  `database.directUrl` on `5432`), kind (with non-empty `podAnnotations`), and
  observability (default and HTTPS webhook).
- `check_deploy_workflow.py`, `check_deploy_safety.py`,
  `check_private_access.py`, `check_backup_restore.py`,
  `check_terraform_policy.py`, `check_aks_render.py`, and
  `check_observability.py` all passed.
- Not verified live: Azure Service Bus KEDA Data Owner metrics access, built-in
  PgBouncer port 6432 runtime traffic / direct port 5432 migration, blob
  versioning/soft delete apply, in-cluster `cert-manager`/`otel-collector`
  target scrapes, and `Gateway`/`Certificate`/`WebApplicationFirewallPolicy`
  readiness waits. Local Terraform CLI is 1.5.7 (below pinned version), so
  `terraform init -backend=false` / `validate` runs in CI.

**Merged:** PR #33 (`56c77c4`) on 2026-12-26; 15/15 CI checks passed (incl.
Terraform 1.15.8 `validate`, `helm`, `python` retrieval harness tests,
`integration`, `smoke`, `drill`, and `CodeQL`). Live Azure verification remains
in ticket 34.
