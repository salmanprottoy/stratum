# Security

## Reporting

Report vulnerabilities privately to the maintainers — **do not** open a public
issue for a suspected tenant-isolation, authentication, or credential problem.

- **Preferred:** Open a
  [GitHub Private Security Advisory](https://github.com/salmanprottoy/stratum/security/advisories/new).
- **Email:** Contact `salman.prottoy@gmail.com`.

Please include the affected endpoint or component, minimal reproduction steps,
and expected impact. We aim to acknowledge reports within 3 business days and
share a remediation timeline once confirmed.

## Tenant isolation

- Every document, chunk and search query is scoped with
  `WHERE tenant_id = $1`. The API key middleware resolves the tenant before any
  handler runs.
- A cross-tenant read returns `404`, never `403`, so the API does not confirm
  that a document exists.
- Integration tests cover cross-tenant reads and searches.
- Chunks are deleted and re-inserted inside one transaction when a document is
  reprocessed. A redelivered event cannot create a second chunk set.
- Per-tenant request rate limits, upload quotas and monthly AI spend caps are
  stored in PostgreSQL so replicas share them. Quota checks lock the tenant row
  in the upload transaction. Paid AI calls reserve spend atomically under the
  cap before calling the provider. See [`docs/tenant-limits.md`](docs/tenant-limits.md).

## Credentials

- Generated API keys are 32 random bytes (256 bits). They are stored as
  SHA-256 digests in `tenant_api_keys` for a fast, deterministic lookup. This is
  not password storage; a slow hash is unnecessary at this entropy. The
  plaintext is printed once by `seed` and never persisted. Do not register a
  human-chosen key outside local demos.
- Local Azurite uses the public emulator key. It is not a secret.
- Azure deployments use Workload Identity (OIDC). No connection strings are
  mounted into pods. `DefaultAzureCredential` is used in Go and Python, and KEDA
  uses `TriggerAuthentication` with `provider: azure-workload`.
- Terraform creates one user-assigned identity per service with the narrowest
  built-in role.
- The GitHub deploy workflow uses OIDC, not a client secret. Entra trusts the
  federated subject `repo:<owner>/<repo>:environment:aks`; the workflow has
  `contents: read` and `id-token: write` only. Its actions are pinned to full
  commit SHAs. The `aks` environment should require reviewers and allow only
  `main`.
- Terraform state uses the `azurerm` backend with Entra ID auth
  (`use_azuread_auth = true`). The bootstrap disables shared-key access and
  blob public access on the state account, and sets any existing state
  container to private. The state contains the PostgreSQL admin password, so
  access is limited to the deploy principal and operators. The bootstrap also
  puts a `CanNotDelete` Azure lock on the state resource group, enables blob
  versioning and 30-day blob delete retention on the state account, and
  Terraform puts a `CanNotDelete` lock on the application resource group and
  `prevent_destroy` lifecycles on the data services and lock. The deploy
  workflow checks the saved plan with `terraform show -json` and stops before
  apply if any resource action deletes or replaces a resource; approved
  destructive changes use the reviewed manual runbook path.
- Terraform requires a `budget_alert_email` and a `monthly_budget_amount` of at
  least 1, and creates a monthly subscription budget alert at 80% actual, 100%
  forecasted and 100% actual spend. The budget sends email only and does not
  stop spending. The deploy principal needs subscription budget permission
  (`Microsoft.Consumption/budgets/write`) even when `DEPLOY_SCOPE` is narrower.
  The deploy workflow checks the Helm rollback path, runs a post-deploy smoke
  test through port-forwards with bounded `curl` requests, and attempts a
  guarded recovery when smoke fails. During smoke-failure recovery it verifies
  the release deployment marker and revision before uninstall; the check is
  not atomic with uninstall. It never automatically rolls back an existing
  release because schema compatibility cannot be confirmed after an earlier
  failed upgrade; a first install or non-live release that deployed the
  expected baseline revision is uninstalled only after ownership is confirmed.
  The deploy command's `--atomic` flag can still roll back a failed upgrade
  before smoke runs, and that atomic rollback does not revert migrations. The
  workflow concurrency group serializes workflow runs only, not manual Helm
  commands; operators must freeze deploys, rollbacks, uninstalls and manual
  release changes from before baseline capture until smoke and recovery finish.
  A smoke failure does not guarantee the previous release was restored. The seed key is passed through
  the smoke step environment and is not echoed, but `scripts/smoke.sh` puts it
  in `curl -H` arguments, so it is visible in the runner process list during
  that step. The workflow also writes `SEED_API_KEY` to the mode-0600 values
  overlay at `$RUNNER_TEMP/stratum-aks-values.json` (removed by the final
  `Clean up runner secret files` step) and passes it to Helm with `-f`, which
  stores the values in the Helm release Secret. As of ticket 47, the seed Job
  reads `SEED_API_KEY` via `secretKeyRef` from a dedicated `*-seed-env`
  post-install/post-upgrade hook Secret (not CLI arguments and not the shared
  runtime Secret) and deletes that hook Secret on hook success. Restrict access
  to the namespace and Helm release Secret.
- The deploy principal gets `AcrPush` on the registry and
  `Azure Kubernetes Service RBAC Cluster Admin` on the cluster. The bootstrap
  gives it `Contributor` and `User Access Administrator` on the deploy scope
  and `Storage Blob Data Contributor` on the state container.
- The bootstrap reuses an explicit `AZURE_CLIENT_ID` from the environment or
  repository variable, or creates a new Entra app. It does not select an app by
  display name. After an identity revocation, update both `AZURE_CLIENT_ID`
  inputs to the replacement app ID (or unset both) and verify before rerunning
  bootstrap; a rerun with the revoked app recreates its federated credential
  and state `Storage Blob Data Contributor` grant.
- `POSTGRES_ADMIN_PASSWORD`, `SEED_API_KEY` and `OPENAI_API_KEY` are GitHub
  environment secrets, not repository secrets. The workflow does not echo
  them.
- The AKS observability stack uses ClusterIP Services with no Ingress, separate
  from the API ingress below. Its NetworkPolicies allow the app namespace to
  send OTLP only to the collector, allow Prometheus to scrape app Pods and
  cert-manager metrics on port 9402, and allow Grafana, Prometheus and
  Alertmanager to reach only the Services they need. Other namespaces cannot
  read traces or metrics. Alertmanager keeps a no-op `default` receiver and no
  public egress unless an operator sets an HTTPS `alertmanager.webhook.url`;
  then the chart allows TCP 443 to public addresses only, excluding RFC 1918
  and link-local ranges. The URL is stored in the Alertmanager Secret and Helm
  release Secret, not in git, and is mounted into Alertmanager as a read-only
  config volume. Grafana disables anonymous access and
  sign-up. Its
  admin password is generated into the `grafana-admin` Kubernetes Secret on
  first install unless an operator sets `grafana.adminPassword`; no admin
  password or password hash is in git or Pod annotations.

## External access and private data

- **TLS API edge.** The API is reachable only through an Azure Application
  Gateway for Containers (AGC) Gateway API `Gateway` using the
  `azure-alb-external` GatewayClass. The HTTPS listener on port 443 terminates
  TLS with a cert-manager `Certificate`; the HTTP listener on port 80 returns a
  `301` redirect to HTTPS. Let's Encrypt production issues the certificate via
  HTTP-01 on the Gateway HTTP listener. The `Issuer` account key and
  certificate are Kubernetes Secrets in the release namespace; no certificate
  or account key is committed. The public HTTPS HTTPRoute exposes only
  PathPrefix `/v1` (authenticated and per-tenant rate-limited) and Exact
  `/healthz` (static liveness). `/readyz` performs a database ping and remains
  internal for Kubernetes probes and operator port-forwards; it is not routed
  through AGC.
- **WAF.** The AGC security policy binds an Azure WAF policy in `Prevention`
  mode with `Microsoft_DefaultRuleSet` 2.1, request body checks, 128 KB request
  body limits and a 40 MB file upload limit (the API accepts up to 32 MiB plus
  multipart overhead). AGC does not support OWASP CRS, DRS 2.2 or WAF
  rate-limit rules; per-tenant request limits are enforced in the application.
  An optional `waf_allowed_ip_cidrs` list adds a negated `RemoteAddr` `IPMatch`
  block custom rule for client IP allowlisting. The rule exempts only requests
  whose `RequestUri` begins with `/.well-known/acme-challenge/` so Let's Encrypt
  HTTP-01 validation can still complete. Edge diagnostics are opt-in and off by
  default; when `enable_edge_diagnostics = true`, Terraform creates a Log
  Analytics workspace with a daily ingestion quota and enables
  `TrafficControllerAccessLog` and `TrafficControllerFirewallLog` on the AGC
  traffic controller. It does not create a diagnostic setting on the WAF policy
  resource because Microsoft publishes no supported log categories for that
  resource; the AGC firewall logs carry the WAF policy ID.
- **Authentication work bound.** Every `/v1` request resolves its API key in
  PostgreSQL before the per-tenant rate limiter runs. Each API replica allows
  at most 4 concurrent API-key lookups by default and waits up to 2 seconds for
  a slot; lookups beyond the bound, including excess unauthenticated requests,
  receive HTTP `429` with problem code `auth_overloaded` and
  `Retry-After: 1`. Each rejection increments `auth_overloaded_total`, which
  feeds the `AuthOverloadedHigh` alert. This keeps public unauthenticated
  traffic from occupying
  the whole database connection pool. AGC WAF has no
  rate-limit rule; set `waf_allowed_ip_cidrs` when the client network is known
  and watch `auth_overloaded_total` and the `4xx` request metric for
  authentication floods.
- **AGC controller identity.** Terraform creates a user-assigned identity
  federated to `system:serviceaccount:azure-alb-system:alb-controller-sa` with
  `Reader` on the AKS node resource group, `AppGw for Containers Configuration
  Manager` on the application resource group and `Network Contributor` on the
  AGC subnet. No static Azure credential is stored.
- **Network boundaries.** The module creates a `10.20.0.0/16` VNet with
  dedicated AKS, AGC, private-endpoint and PostgreSQL subnets. The AGC subnet
  is delegated to `Microsoft.ServiceNetworking/trafficControllers`; the
  PostgreSQL subnet is delegated to `Microsoft.DBforPostgreSQL/flexibleServers`.
  The API NetworkPolicy allows port 8080 only from the AGC subnet CIDR and
  port 9090 only from the `observability` namespace. Traffic from the local
  node remains allowed by Kubernetes NetworkPolicy for port-forward
  diagnostics.
- **Private PostgreSQL.** The flexible server has public network access
  disabled, uses the delegated subnet and a linked private DNS zone
  (`<base>.private.postgres.database.azure.com`), has no firewall rule and sets
  `require_secure_transport = ON`. The default SKU is General Purpose
  `GP_Standard_D2ds_v5` (Burstable is rejected) with zone-redundant high
  availability in two different zones, storage auto-grow and 14-day backups.
  The application still connects with `sslmode=require`.
- **Private Blob.** The storage account disables public network access,
  shared-key access and nested public items. The container is private, and a
  private endpoint in the private-endpoint subnet plus a linked
  `privatelink.blob.core.windows.net` zone carries blob traffic. The container
  is created through Azure Resource Manager with the `azapi` provider
  (`azapi_resource.documents_container`), not the Blob data plane, so the
  Terraform runner needs no path to the disabled public endpoint or shared key.
  Workload identity roles grant blob data access; no storage key or connection
  string exists.

## Failure handling

- Outbox publication is at-least-once. Consumers must be idempotent. The worker
  claims only `PENDING` rows and replaces chunks transactionally.
- A poison document gets a stable error code, a `FAILED` row, and a dead-letter
  message. It never spins forever.
- The blob is written before the database commit. A failed insert triggers a
  compensating delete. A crash between the two leaves an orphan blob; it is
  unreachable because no document row references it. A sweeper is future work.

## Known gaps for a production review

- Per-tenant limit overrides and an admin API are future work; every tenant
  currently shares the configured deployment defaults.
- No request-body virus scanning.
- The local Grafana is anonymous with the default password. The AKS Grafana
  disables anonymous access.
- The v0.1.0 threat model does not include a malicious broker.
- The GitHub OIDC deploy workflow, bootstrap, deployment safety guardrails,
  AKS observability stack, AGC TLS ingress/WAF, cert-manager HTTP-01 issuance,
  private endpoints/DNS and zone-redundant failover have not run against
  Azure. Alertmanager has no external notification receiver unless the optional
  HTTPS webhook is configured, and webhook delivery is not live-tested. AGC WAF
  has no rate-limit rule. Edge diagnostics are opt-in and off by default; live
  AGC log ingestion, Log Analytics queries and certificate expiry alerts from
  the cert-manager scrape are unverified against Azure. Client IP
  allowlisting is empty by default. The API bounds concurrent API-key lookups
  per replica, but a distributed authentication flood can still delay
  legitimate requests. The API hostname needs a manual DNS CNAME
  before a certificate is issued. The deploy principal has broad subscription
  roles; split plan and apply identities and review the role scope for
  production. Resource locks and `prevent_destroy` block accidental deletion,
  but an operator with the right roles can remove them through a reviewed
  change. State blob versioning/soft delete and the guarded smoke-failure
  recovery are also unverified against Azure.
- There is no image scan before the ACR push.
