# 41: Safe external access and private data access

**What to build:** Add a TLS ingress with edge controls, private access for
PostgreSQL and Blob, and a reviewed PostgreSQL tier and zone layout. Cover the
changes with guardrail tests and update the deployment docs. Do not deploy.

**Blocked by:** 27

**Status:** done-unverified

**Verification:** Tests were written before the implementation and failed
first. `test_private_access.py` failed with
`ModuleNotFoundError: No module named 'check_private_access'`;
`test_render_aks_values.py` had 24 failures and 1 error for the missing
ingress/CIDR overlay and input validation; `test_guardrails.py` had 23 failures
for missing Gateway/TLS/WAF/certificate/redirect and NetworkPolicy checks. A
follow-up apply-path review found that `azurerm_storage_container` calls the
Blob data plane and would fail with public network access disabled; the new
guardrail test failed first with `AssertionError: False is not true : []`, and
the container now uses `azapi_resource.documents_container`.

The implementation adds:

- Terraform `azurerm` constraint `>= 4.39.0, < 5.0.0` and `azapi` constraint
  `>= 2.0.0, < 3.0.0`; an explicit `10.20.0.0/16` VNet with AKS (`/20`),
  delegated AGC (`/24`), private-endpoint (`/24`) and delegated PostgreSQL
  (`/24`) subnets; AGC subnet association, frontend, WAF policy in Prevention
  mode with DRS 2.1 only, 128 KB body limits, 40 MB upload limit, optional
  `RemoteAddr` IPMatch allowlist custom rule that exempts `RequestUri`
  beginning with `/.well-known/acme-challenge/` for HTTP-01, and AGC
  security policy binding;
  ALB controller user-assigned identity, federated credential and
  least-privilege roles; Blob private endpoint, `privatelink.blob...` zone and
  link, and an ARM-created `azapi_resource.documents_container`
  (`publicAccess = "None"`) because `azurerm_storage_container` uses the
  disabled Blob data plane; PostgreSQL private DNS zone and link, public
  access disabled, no firewall rule, `require_secure_transport = ON`,
  `GP_Standard_D2ds_v5`
  default with Burstable rejected, zone-redundant HA in distinct zones 1/2,
  auto-grow, 14-day backups and `prevent_destroy`; new Terraform outputs.
- Helm `Gateway` (`azure-alb-external`, ALB annotations/frontend, HTTP 80 and
  HTTPS 443 listeners), HTTPS backend `HTTPRoute`, HTTP-to-HTTPS 301 redirect
  `HTTPRoute`, cert-manager `Issuer` (HTTP-01 Gateway solver) and `Certificate`,
  `WebApplicationFirewallPolicy`, and API NetworkPolicy restricted to
  `networkPolicy.apiIngressCidrs` (overlay sets the AGC subnet CIDR).
- `render_aks_values.py` required outputs and hostname/email/CIDR validation;
  deploy workflow `API_HOSTNAME` and `ACME_EMAIL` preflight, outputs export,
  pinned ALB Controller 1.13.1 (Gateway API CRDs and WAF feature) and
  cert-manager v1.19.3 (Gateway API and CRDs) installs, and `Verify ingress`.
- Guardrail script `scripts/ci/check_private_access.py` plus tests, updated AKS
  render guardrails/tests, CI check step, README, security model, deployment
  docs and tickets.

Review pass (2026-12-22, PR #27): fixed CodeRabbit findings: the WAF allowlist
rule now exempts the ACME HTTP-01 challenge path; docs state that the GitHub
workflow does not load `deploy.local.tfvars`; guardrails now check both
`for_each` branches, the ACME exemption, all three ALB role principal IDs, HCL
comments before provider constraints, output `value` assignments, and
NetworkPolicy rules with omitted or ranged ports and selector peers. A
follow-up guardrail also requires the AKS network profile to keep Azure CNI and
NetworkPolicy enforcement so the API NetworkPolicy is active and AGC can reach
Pod IPs.

Fresh review pass (2026-12-22, PR #27, head `280fba3`): CodeRabbit reported one
missing return type annotation and three architecture findings. Fixed the
annotation; restricted the public HTTPS HTTPRoute to PathPrefix `/v1` and Exact
`/healthz` so the database-backed `/readyz` stays internal for Kubernetes
probes and operator port-forwards; documented the state migration from
`azurerm_storage_container.documents` to `azapi_resource.documents_container`
with `terraform state rm` and `terraform import`; and added
`scripts/ci/check_terraform_plan.py` between plan and apply so the workflow
stops on any delete or replacement action and approved migrations use the
reviewed manual runbook path. Greptile still reports out of review credits.

Third review pass (2026-12-22, PR #27, head `0b37bc9`): CodeRabbit reported
five inline findings and one architecture finding. Fixed the deploy workflow
guard so it requires executable, unsuppressed `terraform show -json` and
`scripts/ci/check_terraform_plan.py` commands inside the guard step with
`set -euo pipefail`, instead of checking filename text, with regression tests
for commented-out and `|| true` commands. Updated the runbook to pass
`-var-file=deploy.local.tfvars` and keep the exported password for the
container import, to reconcile the section 3 name-availability gate with an
existing deployment's ownership check, and to document the PostgreSQL
replacement blocker plus a dump, verify, cutover and restore migration
procedure that keeps `prevent_destroy`. Added a per-replica concurrency gate
for API-key lookups in the HTTP API (default 4 concurrent lookups, 2-second
wait, then `429 auth_overloaded` with `Retry-After: 1`) so unauthenticated
public traffic cannot occupy the whole PostgreSQL pool, and documented the
remaining WAF and authentication-flood limits. A follow-up audit pass then
reused the shared deploy-safety shell parser so the plan guard rejects
`set +e` and commands wrapped in dead code or step conditions, added the
`auth_overloaded` response and headers to `contracts/openapi.yaml`, stopped
cancelled waiters from logging a 500, and completed runbook section 4.1 with
the Terraform-managed lock handling, out-of-band deletion of the old cluster
and server, and a new reviewed plan after the state changes.

Fourth review pass (2026-12-22, PR #27, head `ca7e9de`): CodeRabbit reported
one verified inline finding, two architecture findings and two unverified
notes. Fixed the PostgreSQL cutover freeze in runbook section 4.1: pause the
worker ScaledObject before scaling the worker down, wait for all Pods to stop
and through the 5-minute Service Bus lock window, record the queue counters
and row counts, and reconcile the restored counts and queue before opening
writes. Added the stopped-cutover step to restore the resource group
`CanNotDelete` lock, including when the apply fails before it creates the
lock, and retired the old `azurerm_role_assignment.aks_acr_pull` before the
old cluster is deleted because the new kubelet identity replaces it and an
Azure `CanNotDelete` lock also blocks role-assignment deletion; federated
credentials update in place. The docs guard checks the cutover fragments
inside section 4.1 instead of anywhere in the runbook. The HTTP API now
returns a 500 when the authentication lookup ends by context error while the
request context is still live, and returns silently only for a canceled
client. Tests failed first for the guardrail fragments, the section 4.1
scoping, and the 500 path.

Checked on 2026-12-22:

- `python3 -m unittest discover -s scripts/ci -p 'test_*.py'` passed: 410 tests.
- `make check` passed: Go vet and race tests (including the new
  `httpapi` authentication overload, waiter and upstream context-error tests),
  147 pytest passed and 21 skipped, and 18 retrieval tests.
- `helm lint` with `values-kind.yaml` passed; `helm template` with
  `values-aks.yaml` passed `scripts/ci/check_aks_render.py`; the rendered
  observability and app charts passed `scripts/ci/check_observability.py`.
- `terraform fmt -check -recursive`, `terraform init -backend=false` and
  `terraform validate` passed with Terraform 1.15.8, azurerm 4.81.0 and azapi
  2.14.0.
- `check_deploy_workflow.py`, `check_deploy_safety.py`,
  `check_private_access.py` and `check_terraform_policy.py` passed.

Not checked: no Azure credentials or `az` CLI are available on this host, so
there was no Terraform plan/apply, DNS CNAME, certificate issuance, WAF
enforcement, private DNS/endpoint resolution, zone-redundant failover or
live deployment. The deploy workflow was not run. Ticket 34 holds the live
evidence. The module now creates the VNet and moves AKS and PostgreSQL into
the VNet; applying it to a pre-ticket-41 cluster or public database would
replace AKS and PostgreSQL. This is a first-apply change only.

- [x] A TLS ingress on AGC with WAF, HTTP-to-HTTPS redirect, cert-manager
      HTTP-01 issuance and an API NetworkPolicy restricted to the AGC subnet
      is added and guarded by tests.
- [x] PostgreSQL uses a delegated subnet, a linked private DNS zone, no public
      network access and no firewall rule; the reviewed tier is General Purpose
      with zone-redundant HA in distinct zones and 14-day backups.
- [x] Blob storage disables public network access and shared-key access, and
      uses a private endpoint in the private-endpoint subnet with a linked
      `privatelink.blob.core.windows.net` zone and an ARM-created private
      container.
- [x] The deploy workflow pins and installs the AGC ALB Controller 1.13.1 and
      cert-manager v1.19.3 with Gateway API support, and requires
      `API_HOSTNAME` and `ACME_EMAIL`.
- [x] Guardrail tests and docs are updated; `make check` is green.
- [ ] Deploy and record live TLS, WAF, private DNS/endpoint and HA evidence in
      ticket 34.

**Merged:** PR #27 (`29bc09e`) on 2026-12-26; all CI and `CodeQL` checks
passed. Live Azure TLS, WAF, private DNS/endpoint, and zone-redundant HA
verification remains in ticket 34.
