# Deploy Stratum to AKS with GitHub OIDC

**Status:** Implemented, not executed against Azure. The workflow, bootstrap
script, observability chart, safety guardrails and guardrail tests pass
locally. No Azure subscription, AKS cluster or Terraform state was available
for a live run. Ticket 41 adds the AGC Gateway API TLS ingress with WAF and
private PostgreSQL/Blob access; no plan, apply, DNS, certificate, WAF, private
endpoint or zone-redundant failover was live-verified. Ticket 34 holds the live
evidence.

**Use this document to:** bootstrap remote Terraform state and a GitHub OIDC
identity, configure the `aks` environment, run the deploy workflow, verify the
release and roll back.

**Do not use this document to:** claim production readiness or deploy over an
AKS cluster or public PostgreSQL server created before ticket 41. The module
now creates the VNet and moves AKS into its AKS subnet and PostgreSQL from
public access to private VNet integration, so the plan for an existing cluster
or public database shows AKS and PostgreSQL replacements. Stop and use the
migration procedure in runbook section 4.1; do not remove `prevent_destroy` to
force replacement. The API is exposed through the AGC Gateway API HTTPS
listener with WAF; the observability stack remains port-forward only. Do not
bypass the AGC WAF or the API NetworkPolicy with a broad NetworkPolicy rule.
The manual break-glass path remains in
[`aks-servicebus-runbook.md`](aks-servicebus-runbook.md).

## 1. What the workflow does

[`.github/workflows/deploy.yml`](../../.github/workflows/deploy.yml) is a manual
`workflow_dispatch` workflow. It runs only from `main` and uses the GitHub
environment `aks`.

The job:

1. Checks the required repository variables and environment secrets. This
   includes `API_HOSTNAME` and `ACME_EMAIL` and validates their formats.
2. Reads the pinned Terraform version from `.terraform-version`.
3. Runs `terraform fmt -check`, `terraform init` with remote backend config,
   `terraform validate`, a saved `terraform plan`, a destructive-plan check on
   that saved plan, and `terraform apply` of the saved plan if the check passes.
   The check runs `terraform show -json` and stops before apply when any
   resource action deletes or replaces a resource; use the reviewed manual
   runbook path for an approved migration or replacement. Terraform creates
   the VNet and AKS/AGC/private-endpoint/PostgreSQL
   subnets, the AGC frontend and WAF policy, the ALB controller identity and
   roles, the Blob private endpoint and DNS zones/links, and the General
   Purpose zone-redundant PostgreSQL server. It also creates the monthly
   subscription budget alert, the `CanNotDelete` lock on the application
   resource group, and the `prevent_destroy` lifecycles for the data services
   and the lock. When `ENABLE_EDGE_DIAGNOSTICS` is true, it also creates a Log
   Analytics workspace and an AGC diagnostic setting for access and WAF
   firewall logs; diagnostics are off by default. Terraform does not install
   Kubernetes workloads.
4. Reads the Terraform outputs, including the AGC/WAF outputs, the ALB
   controller client ID and the optional edge diagnostics workspace outputs.
5. Logs in to Azure with GitHub OIDC, pushes both `linux/amd64` images to ACR
   with the commit SHA as the tag, and connects to AKS with non-interactive
   `kubelogin` Azure CLI authentication. The `azure/setup-helm` action pins
   Helm v3.18.4 so the `helm list --all` release-state lookup stays supported.
6. Installs the observability stack from `infra/observability` in the
   `observability` namespace: OpenTelemetry collector, Jaeger, Prometheus with
   the SLO and public edge alert rules, cert-manager scraping, Alertmanager and
   Grafana with the pipeline dashboard. When `ALERT_WEBHOOK_URL` is set, it
   routes alerts to that HTTPS webhook receiver; otherwise the default receiver
   stays a no-op.
7. Installs KEDA chart `2.21.1` in `kube-system` with Azure workload identity.
8. Installs the AGC ALB Controller chart `1.13.1` from
   `oci://mcr.microsoft.com/application-lb/charts/alb-controller` in
   `azure-alb-system` with the Terraform-created client ID, Gateway API CRDs
   and the WAF security policy feature, then verifies the controller rollout
   and `azure-alb-external` GatewayClass. It then installs cert-manager
   `v1.19.3` from `oci://quay.io/jetstack/charts/cert-manager` in
   `cert-manager` with Gateway API support and CRDs, and waits for its
   deployments. ALB Controller runs first so the Gateway API CRDs exist before
   cert-manager starts; Prometheus scrapes its Service on port 9402 for the
   certificate expiry alert.
9. Renders a private values overlay from the Terraform outputs and environment
   secrets, including the AGC ALB/frontend/WAF IDs, `API_HOSTNAME`,
   `ACME_EMAIL`, and the AGC subnet CIDR for the API NetworkPolicy. A first
   step records the job start epoch for the time budget and a
   unique deployment marker for this run. From before recording whether the
   application release was live and deployed until smoke and recovery finish,
   freeze concurrent deploys, rollbacks, uninstalls and manual release changes,
   and share the `deploy-aks` concurrency group coordination with all operators.
   It classifies the release from `helm list --all` as live, present or absent,
   and records the highest retained Helm revision separately from the live
   rollback target. The expected deployed revision is the live baseline plus
   one, or the highest retained revision plus one for a present non-live
   release; only a verified absent release uses highest retained revision 0 and
   expected revision 1. An unreadable retained history for a present non-live
   release fails the baseline. After
   verifying the baseline rollback target manifest (the current deployed
   revision, or `uninstall` when no release was live), it reserves the computed
   time for the chart deploy, smoke and recovery from the same stage limits as
   the step timeouts (currently 113 of 180 minutes) immediately before the
   deploy.
10. Runs `helm upgrade --install` with `--atomic`, `--timeout 10m` and the unique
   deployment marker as the release description while capturing its output.
   The 65-minute deploy step covers six Helm `--timeout` waits (deletion of a
   previous migrate Job, pre-upgrade migrate hook, resource readiness, deletion
   of a previous seed Job, post-upgrade seed hook and atomic recovery) plus one
   minute for migration capture. It parses the deployed Helm revision from that
   output with the tested helper and checks it equals the recorded expected
   deployed revision (live baseline plus one, or highest retained revision plus
   one; revision 1 for a verified absent release); a mismatch is recorded as `unknown`
   so recovery does not mutate the release. It reads the
   logs of every migrate Job pod with `--request-timeout=10s`, rejects a
   missing, unreadable, ambiguous or disagreeing pod result, and records
   whether the migrate hook applied migrations (or `unknown`) as operator
   evidence. A no-op migrate hook does not prove schema compatibility with the
   rollback target, because an earlier failed upgrade can leave committed
   migrations.
11. Runs the post-deploy smoke test immediately through port-forwards to the
    API and Jaeger: upload, wait for `INDEXED`, replay, hybrid search and one
    trace. It uses `SEED_API_KEY`, removes the port-forwards when the step
    exits, and gives every readiness and smoke request a positive `curl
    --max-time` or `-m` limit. A poll timeout consumes one attempt; the
    document `FAILED` state still fails at once. The 20-minute smoke step cap
    covers the retry windows and bounded requests. Smoke uses port-forwards, so
    it does not wait for the API DNS CNAME or certificate issuance; verify the
    public HTTPS path in section 4 after creating the DNS record.
12. If the smoke test fails, verifies that the current Helm revision and
    deployment marker still belong to this run, and re-checks ownership
    immediately before uninstall. It never runs automatic Helm rollback of an
    existing release: a failed earlier Helm upgrade can have committed
    migrations, so a later no-op migrate hook does not prove the baseline schema
    is compatible. It uninstalls only a first install or non-live release after
    confirming ownership and the deployed revision matches the expected
    baseline (highest retained revision plus one, or revision 1 for a verified
    absent release), then fails the job so an operator reviews the result and chooses a
    manual schema-checked rollback.
    Helm has no compare-and-set operation, so the re-check narrows but cannot
    eliminate the race with another operator. Keep the release freeze from
    before baseline capture through recovery and share the `deploy-aks`
    concurrency group coordination with all operators.
13. After smoke passes, verifies observability and deployment, lists the
    Gateway, HTTPRoutes, Issuer, Certificate and
    WebApplicationFirewallPolicy (it does not wait for Certificate Ready because
    the DNS CNAME may not exist yet), checks the rollback path for both
    releases with the recorded live-before state, compares the history target
    to the pre-deploy baseline, reads the previous manifests, and writes the
    summary to the job summary.
14. Always removes the runner temporary files, including the values overlay,
    Terraform plan, Terraform outputs, Helm history captures and migrate log
    capture.

The workflow has `contents: read` and `id-token: write` only. It has a
non-cancelling concurrency group. It never uses a client secret, a storage key
or a Service Bus connection string.

## 2. One-time bootstrap

### 2.1 Prerequisites

- Azure CLI logged in to the target subscription.
- Permission to create an Entra app registration and service principal.
- `Contributor` and `User Access Administrator` on the target scope, or
  `Owner`.
- Permission to create subscription budgets (`Microsoft.Consumption/budgets/write`,
  for example `Cost Management Contributor`, or `Contributor`/`Owner` on the
  subscription). The budget resource is subscription-scoped, so a narrower
  `DEPLOY_SCOPE` does not reduce this requirement.
- GitHub CLI (`gh`) authenticated to the repository, for the repository
  variables.
- Terraform 1.15.8 for local checks. The workflow installs the same version
  from `.terraform-version`.
- Helm 3.16 or later and Docker for local checks.
- The `Microsoft.ContainerService`, `Microsoft.ContainerRegistry`,
  `Microsoft.ServiceBus`, `Microsoft.Storage`, `Microsoft.DBforPostgreSQL`,
  `Microsoft.Consumption`, `Microsoft.Authorization`, `Microsoft.Network`,
  `Microsoft.NetworkFunction` and `Microsoft.ServiceNetworking` resource
  providers registered in the subscription. Runbook section 3 has the check.
- Outbound access to `mcr.microsoft.com` and `quay.io` for the ALB Controller
  and cert-manager OCI Helm charts.

The bootstrap creates resources outside the application Terraform state. It is
not run by the deploy workflow.

### 2.2 Run the bootstrap

From the repository root:

```bash
export SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
export GITHUB_REPOSITORY="salmanprottoy/stratum"
export STATE_STORAGE_ACCOUNT="stratumtfstate$(openssl rand -hex 4)"
export BUDGET_ALERT_EMAIL="<approved alerts mailbox>"

./scripts/ci/bootstrap_azure_oidc.sh
```

`STATE_STORAGE_ACCOUNT` must be 3 to 24 lowercase letters or digits and
globally unique. The script also accepts:

| Variable | Default | Purpose |
|---|---|---|
| `AZURE_CLIENT_ID` | repository variable | Reuse an existing Entra app; otherwise create a new one |
| `GITHUB_ENVIRONMENT` | `aks` | Must match the workflow environment |
| `AZURE_LOCATION` | `westeurope` | State resource location |
| `STATE_RESOURCE_GROUP` | `stratum-tfstate` | State resource group |
| `STATE_CONTAINER` | `tfstate` | State container |
| `STATE_KEY` | `stratum/azure.tfstate` | Terraform state key |
| `STATE_LOCK_NAME` | `stratum-state-protect` | State resource group lock name |
| `BUDGET_ALERT_EMAIL` | required | Email recipient for Azure budget alerts |
| `MONTHLY_BUDGET_AMOUNT` | `100` | Monthly subscription budget amount, at least 1 |
| `APP_NAME` | `stratum-github-deploy` | Entra app display name |
| `DEPLOY_SCOPE` | subscription | Role scope for the deploy principal |

The script:

- Creates the state resource group, storage account and private container. It
  disables blob public access on the account and sets any existing container
  to private.
- Disables shared-key access on the state account. Terraform uses Entra ID
  auth.
- Enables blob versioning and 30-day blob delete retention on the state
  account so a deleted or overwritten state blob can be recovered.
- Adds a `CanNotDelete` lock to the state resource group. A rerun uses
  `az lock list` and fails if the lookup fails or the existing lock level is
  not `CanNotDelete`. The lock protects the state account and container from
  control-plane deletion and is not managed by the application Terraform
  state.
- Reuses `AZURE_CLIENT_ID` from the environment or the repository variable when
  present. If neither is set, it creates a new Entra app and service principal
  and prints the client ID. It never selects an app by display name. After an
  identity revocation, update both the environment and repository
  `AZURE_CLIENT_ID` to the replacement app ID (or unset both) and verify it
  before rerunning bootstrap; a rerun with the revoked app ID recreates its
  federated credential and state `Storage Blob Data Contributor` grant.
- Creates a federated credential with subject
  `repo:<owner>/<repo>:environment:aks`.
- Grants the deploy principal `Contributor` and
  `User Access Administrator` on `DEPLOY_SCOPE`, and
  `Storage Blob Data Contributor` on the state container.
- Sets these repository variables with `gh variable set`:
  `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`,
  `AZURE_DEPLOY_PRINCIPAL_OBJECT_ID`, `TF_STATE_RESOURCE_GROUP`,
  `TF_STATE_STORAGE_ACCOUNT`, `TF_STATE_CONTAINER`, `TF_STATE_KEY`,
  `BUDGET_ALERT_EMAIL` and `MONTHLY_BUDGET_AMOUNT`.

The script does not create a client secret. It does not create the GitHub
environment or its secrets.

### 2.3 Create the GitHub environment

In **Settings → Environments**, create `aks` and add:

- Required reviewers. The workflow waits for approval before it starts.
- Deployment branches: `main` only.

The environment name is part of the OIDC subject. If you rename it, update the
federated credential in Entra.

### 2.4 Set the environment secrets

Generate a PostgreSQL password and a seed key. Do not commit either value.

```bash
openssl rand -base64 32
printf 'sk_stratum_%s\n' "$(openssl rand -hex 32)"
```

Set the secrets on the `aks` environment. The commands prompt for the value, so
it does not enter shell history:

```bash
gh secret set POSTGRES_ADMIN_PASSWORD --env aks --repo salmanprottoy/stratum
gh secret set SEED_API_KEY --env aks --repo salmanprottoy/stratum
gh secret set OPENAI_API_KEY --env aks --repo salmanprottoy/stratum
```

`OPENAI_API_KEY` is required only when `EMBEDDING_PROVIDER` or `LLM_PROVIDER`
is `openai`. The providers default to `fake`, so the first infrastructure run
can avoid provider cost.

`ALERT_WEBHOOK_URL` is an optional `aks` environment secret. Leave it unset to
keep the Alertmanager default receiver with no external delivery. Set it to an
HTTPS webhook URL to route alerts to the bundled `webhook` receiver:

```bash
gh secret set ALERT_WEBHOOK_URL --env aks --repo salmanprottoy/stratum
```

The workflow rejects values that are not `https://` URLs with no spaces. It
writes a mode-0600 JSON Helm values file in `$RUNNER_TEMP` (an empty object
when the secret is unset, or `alertmanager.webhook.url` when set) and removes
the file in the final cleanup step. The URL is also
stored in the `stratum-observability` Helm release Secret and in the
`alertmanager-config` Kubernetes Secret; restrict namespace and Secret access.
Webhook delivery is not live-tested. Prometheus sends only processed alerts,
not raw logs, and the NetworkPolicy allows only TCP 443 to public destinations
when the webhook is enabled.

The PostgreSQL password must have 8 to 128 characters and at least three of:
uppercase, lowercase, digits and symbols. The render script URL-encodes it.

### 2.5 Set the required ingress repository variables

The public API hostname and Let's Encrypt account email are required repository
variables. Set them before the workflow run:

```bash
gh variable set API_HOSTNAME --body "api.<your-domain>" --repo salmanprottoy/stratum
gh variable set ACME_EMAIL --body "<approved mailbox>" --repo salmanprottoy/stratum
```

`API_HOSTNAME` must be a lowercase DNS hostname with at least one dot and no
scheme, port or path; the workflow rejects invalid values in preflight.
`ACME_EMAIL` receives Let's Encrypt certificate notices. The first workflow run
can create the infrastructure before a DNS record exists. After it completes,
create a CNAME at your DNS provider from `API_HOSTNAME` to
`terraform output -raw agc_frontend_fqdn` so cert-manager's HTTP-01 challenge
can succeed. Terraform does not manage your external DNS zone.

### 2.6 Optional repository variables

The workflow reads these repository variables:

| Variable | Default | Purpose |
|---|---|---|
| `EMBEDDING_PROVIDER` | `fake` | `fake` or `openai` |
| `LLM_PROVIDER` | `fake` | `fake` or `openai` |
| `EMBEDDING_BASE_URL` | `https://api.openai.com/v1` | Embedding endpoint |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Embedding model |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | LLM endpoint |
| `LLM_MODEL` | `gpt-4o-mini` | LLM model |
| `OTEL_ENDPOINT` | `values-aks.yaml` collector URL | Optional OTLP endpoint override; empty keeps `http://otel-collector.observability.svc.cluster.local:4317`. The workflow rejects other values before deploy because post-deploy smoke verifies traces in the bundled Jaeger |
| `MONTHLY_BUDGET_AMOUNT` | `100` | Monthly subscription budget amount in the subscription billing currency; values below 1 are rejected |
| `ENABLE_EDGE_DIAGNOSTICS` | `false` | Set to `true` to create the Log Analytics workspace and AGC diagnostic setting for access and WAF firewall logs; off by default to control cost |
| `EDGE_DIAGNOSTICS_RETENTION_DAYS` | `30` | Log Analytics retention in days, 30 to 730, when edge diagnostics are enabled |
| `EDGE_DIAGNOSTICS_DAILY_QUOTA_GB` | `1` | Daily Log Analytics ingestion cap in GB when edge diagnostics are enabled; use `-1` for no cap |

`BUDGET_ALERT_EMAIL` is required and has no default. The bootstrap sets it;
otherwise set it with `gh variable set BUDGET_ALERT_EMAIL`. The workflow
preflight fails when it is empty.

Opt-in edge diagnostics create a `PerGB2018` Log Analytics workspace with the
configured retention and daily ingestion cap. The AGC traffic controller
enables `TrafficControllerAccessLog` and `TrafficControllerFirewallLog`; WAF
logs come from the AGC resource, identified by the WAF policy ID, because
Microsoft publishes no diagnostic log categories for the WAF policy resource
itself. The workflow passes defaults unless these repository variables are set;
set them with `gh variable set`, for example:

```bash
gh variable set ENABLE_EDGE_DIAGNOSTICS --body true --repo salmanprottoy/stratum
```

Enabling diagnostics starts new Terraform resources; disabling them after they
exist produces a destroy plan, which the workflow's destructive-plan check
stops before apply. Use the reviewed manual runbook path to remove an enabled
diagnostics workspace and diagnostic setting.

The workflow uses Terraform defaults for the PostgreSQL tier, zones and backups
(`GP_Standard_D2ds_v5`, zones `1` and `2`, 14-day backups) and for
`waf_allowed_ip_cidrs` (empty). It does not pass overrides for those Terraform
variables and does not load `deploy.local.tfvars`. A later workflow run would
plan the defaults and revert a value set only in a local file. If the approved
deployment needs a different SKU, zones, retention or WAF client IP allowlist,
make a reviewed change to the Terraform variable defaults (or add a workflow
input that the deploy workflow passes) before the run. Use
`deploy.local.tfvars` only for manual Terraform runs, not for settings that a
workflow deployment must keep.

Set them with `gh variable set`, for example:

```bash
gh variable set EMBEDDING_PROVIDER --body openai --repo salmanprottoy/stratum
gh variable set LLM_PROVIDER --body openai --repo salmanprottoy/stratum
```

## 3. Run the workflow

1. Open **Actions → deploy → Run workflow**.
2. Select `main`.
3. Approve the `aks` environment when GitHub asks.
4. Watch the job. The first run creates the Azure resources and can take
   several minutes.

The workflow builds both images with the commit SHA as the tag. It does not
push `latest`. The Terraform plan is saved, checked for destructive actions
and applied only if no resource is deleted or replaced; there is no
`-auto-approve` path. The preflight rejects missing or invalid `API_HOSTNAME`
and `ACME_EMAIL` and a missing `BUDGET_ALERT_EMAIL`. The Terraform plan
contains the VNet/subnets, AGC/WAF edge, ALB controller identity, private
endpoints/DNS and zone-redundant PostgreSQL server, plus the budget alert,
resource group lock and destroy protections. The plan check stops the job
before apply on any delete or replacement, including an AKS replacement for a
pre-ticket-41 cluster because the cluster moves into the module VNet. The job
does not wait for plan approval; for a destructive or migration plan, stop and
use the manual runbook path, which has a documented plan approval stop.

After the Helm deploy, the workflow runs the post-deploy smoke test
immediately. Smoke uses port-forwards and does not depend on DNS or
certificate issuance. A failed smoke step fails the run and triggers guarded
recovery using the pre-deploy baseline. After smoke passes, the workflow
verifies observability, deployment and ingress objects, checks the rollback
path for both releases, and leaves the rollback commands in the step summary.
It lists the Certificate but does not wait for `Ready=True`; create the DNS
CNAME to `terraform output -raw agc_frontend_fqdn` and verify in section 4.1.

## 4. Verify

Before running the checks, open a fresh shell, log in, and set the values from
the workflow run and Terraform outputs:

```bash
export GITHUB_SHA="<commit SHA from the workflow run>"
export RESOURCE_GROUP="<resource_group output>"
export CLUSTER_NAME="<cluster_name output>"
export ACR_NAME="<acr_name output>"
export NAMESPACE="<namespace output>"
export RELEASE_NAME="<release_name output>"
export API_HOSTNAME="<repository variable API_HOSTNAME>"
az login
az aks install-cli --kubelogin-version v0.2.22
az aks get-credentials --resource-group "$RESOURCE_GROUP" \
  --name "$CLUSTER_NAME" --overwrite-existing
kubelogin convert-kubeconfig -l azurecli
```

The signed-in operator needs `Storage Blob Data Contributor` on the state
container; the bootstrap grants that role only to the deploy principal.
Runbook section 4 has the one-time role grant command. Initialize the remote
backend in this fresh shell before reading outputs:

```bash
export TF_STATE_RESOURCE_GROUP="<state resource group>"
export TF_STATE_STORAGE_ACCOUNT="<state storage account>"
export TF_STATE_CONTAINER="tfstate"
export TF_STATE_KEY="stratum/azure.tfstate"
cd infra/terraform/azure
terraform init -input=false \
  -backend-config="resource_group_name=$TF_STATE_RESOURCE_GROUP" \
  -backend-config="storage_account_name=$TF_STATE_STORAGE_ACCOUNT" \
  -backend-config="container_name=$TF_STATE_CONTAINER" \
  -backend-config="key=$TF_STATE_KEY"
```

Run the `terraform output` commands in this section from
`infra/terraform/azure`; the shell stays in that directory after `cd`. Read
the edge and database outputs:

```bash
terraform output -raw agc_frontend_fqdn
terraform output -raw agc_id
terraform output -raw waf_policy_id
terraform output -raw postgres_private_dns_zone
```

Record these items in [ticket 34](../../.scratch/stratum/issues/34-aks-deployment.md):

- Workflow run URL, commit SHA and environment approval.
- Terraform plan/apply result and the state key.
- Terraform guardrails: budget name and amount, alert recipient, the
  `CanNotDelete` lock on `$RESOURCE_GROUP`, the `CanNotDelete` lock on the
  state resource group, state blob versioning and 30-day delete retention,
  and `prevent_destroy` on the data services and lock. Use
  `terraform output -raw budget_name`,
  `terraform output -raw resource_group_lock`, `az consumption budget list`,
  and `az lock list --resource-group ...`.
- AGC/WAF edge: `agc_id`, `agc_frontend_name`, `agc_frontend_fqdn`, `waf_policy_id`,
  `alb_controller_identity_client_id`, ALB controller and cert-manager chart
  versions, DNS CNAME, Certificate Ready status, HTTPS `/healthz`, HTTP 301
  redirect, WAF block result and API NetworkPolicy AGC CIDR. Use the commands
  in section 4.1.
- Private data: PostgreSQL private DNS zone, delegated subnet, `Disabled`
  public access, empty firewall rules, `GP_Standard_D2ds_v5`, zones 1/2,
  zone-redundant HA and 14-day backups; Blob `Disabled` public access, shared
  key disabled, private endpoint state and private DNS resolution.
- Both image tags and digests:
  ```bash
  az acr repository show --name "$ACR_NAME" \
    --image stratum/ingest-api:"$GITHUB_SHA" --query digest -o tsv
  az acr repository show --name "$ACR_NAME" \
    --image stratum/ai-worker:"$GITHUB_SHA" --query digest -o tsv
  ```
- Observability release, Pods and Services:
  ```bash
  helm history stratum-observability -n observability
  kubectl -n observability get pods,svc
  ```
  The collector Service must be `otel-collector` on port 4317. Check targets,
  rules, alerts and the dashboard:
  ```bash
  kubectl -n observability port-forward svc/prometheus 9090:9090
  # Open http://127.0.0.1:9090/targets and http://127.0.0.1:9090/alerts.
  kubectl -n observability port-forward svc/alertmanager 9093:9093
  # Open http://127.0.0.1:9093 to see routed alerts.
  kubectl -n observability port-forward svc/grafana 3000:3000
  kubectl -n observability get secret grafana-admin \
    -o jsonpath='{.data.admin-password}' | base64 -d; echo
  # Log in as admin and open the Stratum folder -> Stratum pipeline.
  kubectl -n observability port-forward svc/jaeger 16686:16686
  ```
  The targets are `ingest-api`, `outbox-relay`, `ai-worker`, `otel-collector`
  and `cert-manager` (`cert-manager.cert-manager.svc.cluster.local:9402`).
  Prometheus discovers the app Pods through the headless `*-metrics` Services,
  which publish not-ready Pod addresses, so it scrapes every API, relay and
  worker Pod, including unhealthy Pods. The worker target is down while KEDA
  keeps it at zero replicas. Prometheus must list the seven rules from
  `alerts.yaml`: the four SLO rules plus `Ingest5xxResponsesHigh`,
  `AuthOverloadedHigh` and `PublicCertificateExpirySoon`. The certificate rule
  uses `certmanager_certificate_expiration_timestamp_seconds` collected from
  cert-manager. The workflow also runs `promtool check config` and `promtool
  check rules` inside the Prometheus Pod. It waits up to 60 seconds, with a
  5-second timeout per request, until the healthy API and relay target counts
  match their Deployment replicas; the worker may be absent. With no webhook
  URL, the default Alertmanager receiver has no external notification
  integration. When `ALERT_WEBHOOK_URL` is set, the route receiver is `webhook`
  and the `alertmanager-config` Kubernetes Secret contains the HTTPS URL and
  `send_resolved: true`; the Alertmanager config Secret is mounted read-only
  and its checksum triggers a rollout when it changes. The certificate expiry
  alert covers every cert-manager Certificate, including the public API
  certificate, and has no scrape-time `absent` check.
- KEDA chart version and the `keda-operator` service account annotations.
- Helm release status and the migrate and seed Job results:
  ```bash
  helm history "$RELEASE_NAME" -n "$NAMESPACE"
  kubectl -n "$NAMESPACE" get pods,jobs,scaledobject
  ```
- The live upload, `INDEXED`, search, malformed-PDF `FAILED` and dead-letter
  checks in runbook section 10.
- The `Check rollback path` step summary and the `Post-deploy smoke` result.
- Worker scale-out and scale-in.

### 4.1 Create the API DNS record and verify the edge

The API uses the AGC Gateway API HTTPS listener. The certificate cannot be
issued until `API_HOSTNAME` resolves to the AGC frontend. Create a CNAME at your
DNS provider:

```text
<API_HOSTNAME> CNAME <terraform output -raw agc_frontend_fqdn>
```

Wait for DNS propagation and inspect the Gateway API and cert-manager objects:

```bash
dig +short CNAME "$API_HOSTNAME"
kubectl -n "$NAMESPACE" get gateway,httproute,issuer,certificate
kubectl -n "$NAMESPACE" get challenges
kubectl -n "$NAMESPACE" describe certificate "${RELEASE_NAME}-stratum-api-tls"
kubectl -n "$NAMESPACE" get webapplicationfirewallpolicy.alb.networking.azure.io -o yaml
```

Wait until the Certificate is `Ready=True` and the challenge is valid. Then
check TLS and the HTTP redirect:

```bash
curl -fsS --max-time 10 "https://$API_HOSTNAME/healthz"
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' --max-time 10 \
  "http://$API_HOSTNAME/healthz"
# Expected redirect: 301 https://$API_HOSTNAME/healthz
```

Check the WAF policy settings (Prevention, DRS 2.1, request body and file upload
limits):

```bash
az resource show --ids "$(terraform output -raw waf_policy_id)" \
  --query "{settings:properties.policySettings,rules:properties.managedRules.managedRuleSets[].{type:ruleSetType,version:ruleSetVersion}}" -o json
```

AGC does not support WAF rate-limit rules; do not add one. To verify blocking,
send a request that DRS blocks (for example a query string containing a SQL
injection pattern) and expect HTTP `403`. Edge diagnostics are off by default.
When `enable_edge_diagnostics = true` (or repository variable
`ENABLE_EDGE_DIAGNOSTICS=true`), Terraform creates a Log Analytics workspace and
an AGC diagnostic setting for `TrafficControllerAccessLog` and
`TrafficControllerFirewallLog`; check
`terraform output -raw edge_diagnostics_workspace_id` and query the
`AGCAccessLogs` and `AGCFirewallLogs` tables in Log Analytics. Without the
opt-in, use the test request and WAF policy settings as evidence.
If `waf_allowed_ip_cidrs` is non-empty, requests from outside the allowlist get
HTTP `403` from the custom `RemoteAddr` `IPMatch` block rule before the managed
rules run. The rule exempts requests whose URI begins with
`/.well-known/acme-challenge/` so HTTP-01 certificate validation still works.

Check private data settings:

```bash
export BASE="<name_prefix plus environment, e.g. stratumdev>"
az postgres flexible-server show -g "$RESOURCE_GROUP" -n "pg-$BASE" \
  --query "{publicNetworkAccess:network.publicNetworkAccess,delegatedSubnet:network.delegatedSubnetResourceId,privateDnsZone:network.privateDnsZoneArmResourceId,sku:sku.name,zone:availabilityZone,ha:highAvailability,backups:backup.backupRetentionDays}" -o json
az postgres flexible-server firewall-rule list -g "$RESOURCE_GROUP" -s "pg-$BASE" -o table
az storage account show -n "$(terraform output -raw storage_account)" -g "$RESOURCE_GROUP" \
  --query "{publicNetworkAccess:publicNetworkAccess,allowSharedKeyAccess:allowSharedKeyAccess,privateEndpoints:privateEndpointConnections[].privateLinkServiceId}" -o json
az network private-endpoint show -n "pe-$BASE-blob" -g "$RESOURCE_GROUP" \
  --query "{subnet:subnet.id,state:privateLinkServiceConnections[0].privateLinkServiceConnectionState.status,group:privateLinkServiceConnections[0].groupIds}" -o json
```

Expected: PostgreSQL `publicNetworkAccess` is `Disabled`, delegated subnet and
private DNS zone are set, SKU is `GP_Standard_D2ds_v5`, HA mode is
`ZoneRedundant` with standby zone `2`, backups are `14` days and the firewall
rule list is empty. Blob `publicNetworkAccess` is `Disabled`,
`allowSharedKeyAccess` is `false`, `pe-$BASE-blob` is connected to the `blob`
group in the private-endpoint subnet, and both private DNS zones
(`privatelink.blob.core.windows.net` and
`$BASE.private.postgres.database.azure.com`) are linked to the VNet. Confirm
from inside the cluster if needed:

```bash
kubectl -n "$NAMESPACE" run dns-check --rm -i --restart=Never \
  --image=busybox:1.36 -- nslookup "pg-$BASE.postgres.database.azure.com"
```

The name must resolve to a private address in the VNet. The port-forward below
remains useful for diagnostics and for the live upload checks:

```bash
kubectl -n "$NAMESPACE" port-forward \
  "svc/${RELEASE_NAME}-stratum-api" 8080:8080
```

The API checks in runbook section 10 still work through the port-forward; the
same checks can use `https://$API_HOSTNAME` after the certificate is Ready.

## 5. Security model

- **No static Azure credential.** GitHub requests a short-lived OIDC token.
  Entra trusts only the repository and environment subject. The workflow has
  no `creds`, client secret or storage key.
- **Environment protection.** The `aks` environment should require reviewers
  and allow only `main`. The workflow also has a `main` guard and a
  non-cancelling concurrency group. A dispatch from another branch is skipped
  by the job guard; the environment branch policy is the second control.
- **Minimal workflow permissions.** `contents: read` and `id-token: write`.
  Workflow actions are pinned to full commit SHAs.
- **Explicit deploy identity.** The bootstrap never adopts an Entra app by display
  name. It uses an explicit client ID from the environment or repository
  variable, or creates a new app and prints the client ID.
- **Remote state.** The `azurerm` backend uses Entra ID auth
  (`use_azuread_auth = true`). The state account has shared-key access and blob
  public access disabled, and the state container is private. The bootstrap
  enables blob versioning and 30-day blob delete retention on the state
  account. The state contains the PostgreSQL admin password, so access is
  limited to the deploy principal and operators.
- **Cost and destroy guardrails.** Terraform creates a monthly subscription
  budget with an amount of at least 1 and alerts at 80% actual, 100%
  forecasted and 100% actual spend to the required `BUDGET_ALERT_EMAIL`. The
  deploy principal needs subscription budget permission even when
  `DEPLOY_SCOPE` is narrower; grant it separately or keep budget ownership with
  an operator. A `CanNotDelete` Azure lock protects the
  application resource group, and the bootstrap adds a separate
  `CanNotDelete` lock to the state resource group. The GitHub deploy workflow
  checks the saved plan with `terraform show -json` and stops before apply if
  any resource action deletes or replaces a resource; approved destructive
  changes use the reviewed manual runbook path. Lifecycle
  `prevent_destroy = true` protects the PostgreSQL server and database, the
  storage account and container, the Service Bus namespace and queue, and the
  resource group lock. The budget sends email only and does not stop spending.
  The AGC, WAF policy, private endpoint and zone-redundant General Purpose
  PostgreSQL add cost; HA roughly doubles database compute. Review the monthly
  budget before apply.
- **AGC TLS ingress and WAF.** The chart renders a Gateway API `Gateway` on
  `azure-alb-external` bound to the Terraform-created AGC frontend. HTTPS 443
  terminates a cert-manager Certificate issued by Let's Encrypt production via
  HTTP-01 on the HTTP 80 listener; HTTP 80 returns a 301 redirect. The AGC
  security policy binds the Terraform WAF policy in Prevention mode with
  `Microsoft_DefaultRuleSet` 2.1, 128 KB request body limits and a 40 MB upload
  limit. AGC does not support OWASP CRS, DRS 2.2 or WAF rate-limit rules; the
  application enforces per-tenant limits. `waf_allowed_ip_cidrs` is optional and
  empty by default; when set, the block rule exempts only the
  `/.well-known/acme-challenge/` path so HTTP-01 issuance and renewal work.
  The cert-manager account key and TLS certificate are
  Kubernetes Secrets in the release namespace. The public HTTPS HTTPRoute
  exposes only PathPrefix `/v1` (authenticated and per-tenant rate-limited)
  and Exact `/healthz` (static liveness). `/readyz` performs a database ping
  and is not routed through AGC; Kubernetes probes and operator port-forwards
  use it internally. The API NetworkPolicy allows
  port 8080 only from the AGC subnet CIDR (`agc_subnet_prefix`) and port 9090
  from the observability namespace.
- **Authentication work bound.** Every `/v1` request checks its API key in
  PostgreSQL before the per-tenant rate limiter runs. Each API replica allows
  at most 4 concurrent API-key lookups by default and waits up to 2 seconds
  for a slot; lookups beyond the bound, including excess unauthenticated
  requests, get `429` with problem code `auth_overloaded` and
  `Retry-After: 1`. Each rejection increments the `auth_overloaded_total`
  counter, and the `AuthOverloadedHigh` alert fires when the 5-minute rate
  exceeds 0.05 per second for 5 minutes. This keeps public unauthenticated
  traffic from occupying the whole database connection pool. AGC WAF has no
  rate-limit rule; set `waf_allowed_ip_cidrs` when the client network is known
  and watch `auth_overloaded_total` and the `4xx` request metric for
  authentication floods.
- **ALB controller identity and private data.** Terraform creates a
  user-assigned identity federated to
  `system:serviceaccount:azure-alb-system:alb-controller-sa` with `Reader` on
  the AKS node resource group, `AppGw for Containers Configuration Manager` on
  the application resource group and `Network Contributor` on the AGC subnet.
  The `10.20.0.0/16` VNet has dedicated AKS, AGC, private-endpoint and
  PostgreSQL subnets; the AGC and PostgreSQL subnets are delegated. PostgreSQL
  has public access disabled, the delegated subnet, private DNS
  (`<BASE>.private.postgres.database.azure.com`), no firewall rule,
  `require_secure_transport = ON`, `GP_Standard_D2ds_v5` zone-redundant HA in
  distinct zones 1 and 2, auto-grow, 14-day backups and `prevent_destroy`. Blob
  disables public access, shared-key access and nested public items, keeps the
  `documents` container private, and uses a private endpoint in the
  private-endpoint subnet with a linked `privatelink.blob.core.windows.net`
  zone plus workload identity data roles. The container is created through ARM
  with the `azapi` provider (`azapi_resource.documents_container`), not the
  Blob data plane, so Terraform does not call the disabled public endpoint or
  use a shared key. No storage key or connection string is mounted.
- **Post-deploy verification.** The smoke step port-forwards the API and
  Jaeger; the public API is exposed only through the AGC HTTPS listener with
  WAF. Every readiness and smoke request has a
  `curl --max-time` limit, so a stalled request fails the smoke step and can
  trigger rollback. It passes `SEED_API_KEY` through the step environment and
  does not echo it. The seed key is visible in `curl -H` arguments on the
  runner while smoke runs, is written to the mode-0600 values overlay in
  `$RUNNER_TEMP` (removed by the final cleanup step), is stored in the Helm
  release Secret, and is in the seed Job command; restrict namespace and
  release Secret access and delete the seed Job after every deployment,
  including upgrades. The rollback path check validates Helm history and
  previous revision manifests. If smoke fails, the workflow verifies that the
  current release deployment marker and revision belong to this run. It never
  runs automatic Helm rollback of an existing release because schema
  compatibility with the baseline cannot be confirmed after an earlier failed
  upgrade; the operator checks schema compatibility and rolls back manually.
  It uninstalls only a first install or non-live release that deployed the
  expected baseline revision (highest retained revision plus one, or revision 1
  for a verified absent release) after confirming ownership, and fails the job.
  The deploy step itself uses `--atomic`, which can roll back a failed upgrade
  before smoke runs; committed migrations remain after that atomic recovery, so
  operators check schema compatibility before retrying. Migration logs come from
  every Job pod with bounded requests and any missing, ambiguous or disagreeing
  attempt yields `unknown`. An operator removes the guardrails only in a
  reviewed teardown.
- **Non-interactive AKS auth.** The workflow installs `kubelogin` v0.2.22 into
  `$HOME/.local/bin`, adds that directory to `$GITHUB_PATH`, and converts the
  kubeconfig to `azurecli` login mode so `kubectl` uses the OIDC Azure CLI
  session.
- **Separate deploy roles.** Terraform grants the deploy principal `AcrPush`
  on the registry and `Azure Kubernetes Service RBAC Cluster Admin` on the
  cluster. The bootstrap grants `Contributor` and
  `User Access Administrator` on the deploy scope.
- **Environment-scoped secrets.** `POSTGRES_ADMIN_PASSWORD`, `SEED_API_KEY`
  and `OPENAI_API_KEY` are environment secrets, not repository secrets.
- **Commit-tagged images.** The commit SHA is the tag. A rerun of the same
  commit rebuilds and pushes the same tag, so the tag can point to replacement
  content. Record the digest for each run; a new commit gets a new tag.
- **Plan then apply.** The workflow saves the plan and applies that file. It
  does not apply an unreviewed fresh plan.
- **Observability access.** Collector, Prometheus, Alertmanager, Grafana and
  Jaeger are ClusterIP Services with no Ingress, separate from the API ingress
  above. The app NetworkPolicies allow port 9090 only from the `observability`
  namespace. The observability
  NetworkPolicies allow the app namespace to send OTLP only to the collector,
  allow Prometheus to scrape only the app Pods and reach the collector and
  Alertmanager, allow Grafana to reach only Prometheus and Jaeger, and allow no
  Pod ingress to Grafana. Other namespaces cannot read traces or metrics.
  Grafana disables anonymous access and sign-up. Its admin password is
  generated into the `grafana-admin` Secret, not stored in git. The chart does
  not put a password hash in Pod annotations.

The bootstrap roles are broad because Terraform creates the resource group and
role assignments. The deploy principal must also have subscription budget
permission (`Microsoft.Consumption/budgets/write`) because the budget is
subscription-scoped; `DEPLOY_SCOPE` does not narrow that resource. For
production, split plan and apply identities and review the role scope. The
current module creates the resource group, so a narrower scope needs an import
or a module change. That is future work.

## 6. Rollback

The workflow does not destroy resources. Choose the smallest rollback:

| Trigger | Action |
|---|---|
| Post-deploy smoke fails | The workflow verifies deployment-marker and revision ownership, never auto-rolls back an existing release, and uninstalls only a first install or non-live release that deployed the expected baseline revision after confirming ownership; it fails the job. Inspect schema compatibility and the release, then use the manual command |
| Bad application revision | `helm rollback <release> <revision> -n <namespace>` |
| Bad observability revision | `helm rollback stratum-observability <revision> -n observability` |
| Bad values or failed first install | `--atomic` removes the failed release; fix the values and rerun |
| Bad upgrade | `--atomic` rolls back to the previous successful revision; fix the values and rerun |
| Bad image | Rerun the workflow on a commit with a good image, or install the previous tag |
| API TLS ingress or WAF config is wrong | Fix the values/overlay or revert the chart change; inspect `Gateway`, `HTTPRoute`, `Issuer`, `Certificate` and `WebApplicationFirewallPolicy` in the release namespace. DNS or certificate problems are fixed at the DNS/provider side, not by app rollback |
| Queue backlog or worker loop | Pause KEDA, stop the API, fix the worker |
| Whole environment | Uninstall the chart, remove the guardrails in a reviewed change, then `terraform destroy` with the remote backend |

A Helm rollback does not run the migration hook. Roll back the application only
when the old code works with the current schema. The migration hook is
`pre-install,pre-upgrade` only. The workflow records whether the migrate hook
applied versions as evidence, but the smoke-failure recovery step never
automatically rolls back an existing release: a failed earlier Helm upgrade can
commit migrations before atomic rollback, and the next run's no-op migrate hook
reports no versions without proving the baseline schema is compatible. Check
schema compatibility and use the manual command. The deploy command uses
`--atomic`, which can still roll back a failed upgrade before smoke runs; the
committed migrations remain, so inspect schema compatibility before retrying.
An uninstall of a first install or non-live release requires the deployment
marker, revision ownership and the expected deployed revision (highest retained
revision plus one, or revision 1 for a verified absent release).

### Emergency access revocation while keeping the deployment

A `CanNotDelete` lock on the application resource group or state resource group
can block deletion of RBAC role assignments at the locked scope. Changing a
principal ID or removing a Terraform role assignment does not revoke the old
grant while the lock exists. This differs from the teardown procedure below.

For an emergency revocation while the deployment stays running, run the
commands from `infra/terraform/azure` with the approved backend initialized.

1. Load the approved Terraform inputs before removing the lock so neither save
   plan can stop for missing variables after the lock is off. Use the approved
   `deploy.local.tfvars` from runbook section 2.1 (or equivalent `TF_VAR_`
   values), read the PostgreSQL password from the secret store without writing
   it to the file, and set the reviewed empty or replacement
   `deploy_principal_id` explicitly:
   ```bash
   export TFVARS_FILE="<absolute path to approved deploy.local.tfvars>"
   test -r "$TFVARS_FILE"
   read -r -s -p "PostgreSQL admin password: " TF_VAR_postgres_admin_password
   export TF_VAR_postgres_admin_password
   export TF_VAR_deploy_principal_id="<reviewed empty or replacement principal object ID>"
   terraform validate
   ```
   Get incident approval and identify the affected scope and lock. Set the
   lock name and resource group explicitly for the selected lock before any
   backup or delete. For the application lock, use
   `terraform output -raw resource_group` and
   `terraform output -raw resource_group_lock`. For the state lock, use the
   bootstrap values. Do not overwrite these selected-lock values later:
   ```bash
   export RESOURCE_GROUP="$(terraform output -raw resource_group)"
   export LOCK_NAME="$(terraform output -raw resource_group_lock)"
   # For the state lock, use:
   # export RESOURCE_GROUP="${TF_STATE_RESOURCE_GROUP:?set TF_STATE_RESOURCE_GROUP}"
   # export LOCK_NAME="${STATE_LOCK_NAME:-stratum-state-protect}"
   az lock show --name "$LOCK_NAME" --resource-group "$RESOURCE_GROUP" -o json \
     > /tmp/stratum-lock-backup.json
   ```
2. Remove only the needed lock with
   `az lock delete --name "$LOCK_NAME" --resource-group "$RESOURCE_GROUP"`.
3. Disable the compromised GitHub OIDC credential immediately in Entra, for
   example delete its federated credential or disable the app registration, so
   no new workflow token can use the old identity.
4. Remove the live role assignments with `az role assignment delete` while the
   lock is absent. Delete **both** Terraform deploy grants (`AcrPush` on ACR and
   `Azure Kubernetes Service RBAC Cluster Admin` on AKS) and any bootstrap
   grants for the compromised principal (`Contributor` and
   `User Access Administrator` on `DEPLOY_SCOPE`, `Storage Blob Data
   Contributor` on the state container). Do not run an ordinary `terraform
   apply` yet: it would recreate any deploy grant still named by the
   compromised `deploy_principal_id` while the lock is absent.
   ```bash
   export REVOKED_PRINCIPAL_ID="<revoked-principal-object-id>"
   APP_RESOURCE_GROUP="$(terraform output -raw resource_group)"
   ACR_ID="$(az acr show --name "$(terraform output -raw acr_name)" \
     --resource-group "$APP_RESOURCE_GROUP" --query id -o tsv)"
   AKS_ID="$(az aks show --name "$(terraform output -raw cluster_name)" \
     --resource-group "$APP_RESOURCE_GROUP" --query id -o tsv)"
   az role assignment delete --assignee "$REVOKED_PRINCIPAL_ID" \
     --role "AcrPush" --scope "$ACR_ID"
   az role assignment delete --assignee "$REVOKED_PRINCIPAL_ID" \
     --role "Azure Kubernetes Service RBAC Cluster Admin" --scope "$AKS_ID"
   az role assignment list --assignee "$REVOKED_PRINCIPAL_ID" --all \
     --query '[].{role:roleDefinitionName,scope:scope}' -o table
   ```
   Delete any bootstrap role grants shown on `DEPLOY_SCOPE` and the state
   container as well. If the compromised principal is the ALB controller
   workload identity, also remove its federated credential and the three
   `azurerm_role_assignment.alb_*` grants in a reviewed Terraform change.
5. Make the durable Terraform and workflow input changes **before restoring the
   lock**. If `deploy_principal_id` still names the revoked principal, the next
   ordinary Terraform apply recreates
   `azurerm_role_assignment.deploy_acr_push` and
   `azurerm_role_assignment.deploy_aks_cluster_admin` in
   `infra/terraform/azure/main.tf`. Set `deploy_principal_id = ""` or update it
   to the replacement principal in a reviewed change. Also update the repository
   variable `AZURE_DEPLOY_PRINCIPAL_OBJECT_ID`: the workflow maps it to
   `TF_VAR_deploy_principal_id`, so a local input change alone does not change
   the next workflow run. Set it to empty (workflow preflight then fails until a
   replacement is ready) or to the replacement principal ID:
   ```bash
   gh variable set AZURE_DEPLOY_PRINCIPAL_OBJECT_ID \
     --repo "$GITHUB_REPOSITORY" --body ""
   # Or, when the replacement principal is ready:
   # gh variable set AZURE_DEPLOY_PRINCIPAL_OBJECT_ID \
   #   --repo "$GITHUB_REPOSITORY" --body "<replacement-principal-object-id>"
   ```
   If the compromised identity is the Entra app that bootstrap selects, update
   `AZURE_CLIENT_ID` in both the environment and the repository variable to the
   replacement app ID (or unset both) before any bootstrap rerun. Bootstrap
   selects an existing app from `AZURE_CLIENT_ID`; a rerun that still sees the
   revoked app ID recreates its federated credential and state `Storage Blob
   Data Contributor` grant. Verify the replacement identity before rerunning
   bootstrap:
   ```bash
   unset AZURE_CLIENT_ID
   gh variable set AZURE_CLIENT_ID --repo "$GITHUB_REPOSITORY" \
     --body "<replacement-app-client-id>"
   # To create a new app instead: gh variable delete AZURE_CLIENT_ID --repo "$GITHUB_REPOSITORY"
   ```

   Set the revoked principal ID, create a private plan directory and a saved
   plan limited to the two deploy role assignments so it cannot recreate the
   lock, and inspect it before any apply:
   ```bash
   export REVOKED_PRINCIPAL_ID="<revoked-principal-object-id>"
   PLAN_DIR="$(mktemp -d)"
   chmod 700 "$PLAN_DIR"
   PLAN_FILE="$PLAN_DIR/revocation.tfplan"
   terraform plan -var-file="$TFVARS_FILE" \
     -target=azurerm_role_assignment.deploy_acr_push \
     -target=azurerm_role_assignment.deploy_aks_cluster_admin \
     -out="$PLAN_FILE"
   terraform show -json "$PLAN_FILE" | python3 -c '
   import json, os, sys
   plan = json.load(sys.stdin)
   revoked = (
       "azurerm_role_assignment.deploy_acr_push",
       "azurerm_role_assignment.deploy_aks_cluster_admin",
   )
   bad = []
   for change in plan.get("resource_changes", []):
       after = change.get("change", {}).get("after") or {}
       if (
           change["address"].startswith(revoked)
           and after.get("principal_id") == os.environ["REVOKED_PRINCIPAL_ID"]
           and any(
               action in ("create", "replace")
               for action in change["change"]["actions"]
           )
       ):
           bad.append(change["address"])
   assert not bad, bad
   '
   ```
   Confirm the plan has no create or replace action that grants either deploy
   role to the revoked principal, then apply only that reviewed saved plan
   while the lock remains removed:
   ```bash
   terraform apply "$PLAN_FILE"
   ```
   Use the same `$PLAN_FILE` path for plan, show and apply.
6. Confirm **both** deploy role assignments and every bootstrap grant for the
   revoked principal are gone before restoring the lock. Stop if the lookup
   itself fails, because an empty failed lookup must not look safe:
   ```bash
   if ! REVOKED_ASSIGNMENTS="$(az role assignment list \
     --assignee "$REVOKED_PRINCIPAL_ID" --all --query '[].id' -o tsv)"; then
     echo "error: failed to verify revoked principal role assignments; not restoring lock" >&2
     exit 1
   fi
   if [ -n "$REVOKED_ASSIGNMENTS" ]; then
     echo "error: revoked principal still has role assignments; not restoring lock" >&2
     exit 1
   fi
   ```
   Do not restore the lock earlier: doing so lets a later ordinary apply
   recreate the revoked grants before the durable change exists.
7. Restore the selected lock only after that verification, with a **separate**
   plan and apply so Terraform's unordered graph cannot recreate it before
   grant deletion is verified.
   For the application lock managed by Terraform:
   ```bash
   LOCK_PLAN="$PLAN_DIR/restore-lock.tfplan"
   terraform plan -var-file="$TFVARS_FILE" \
     -target=azurerm_management_lock.resource_group -out="$LOCK_PLAN"
   terraform apply "$LOCK_PLAN"
   ```
   For the state lock managed by bootstrap, recreate it in the originally
   selected state resource group using the saved `LOCK_NAME` and
   `RESOURCE_GROUP` values only after the same verification:
   ```bash
   az lock create --name "$LOCK_NAME" --resource-group "$RESOURCE_GROUP" \
     --lock-type CanNotDelete --notes "Restore after emergency revocation."
   ```
   Then verify `az lock list` shows `CanNotDelete`, `terraform
   plan` shows no drift, and the revoked principal no longer has any role
   assignment. Remove the private plan directory with `rm -rf "$PLAN_DIR"`.
8. Record the revocation and lock timeline in the incident log. Rotate any
   affected credentials, and keep the teardown procedure below separate from
   this emergency path.

To remove an application lock through Terraform instead of Azure CLI, update
`azurerm_management_lock.resource_group` only in a reviewed change that also
updates `scripts/ci/check_deploy_safety.py` and its tests; the guardrail check
rejects a silent removal.

The guardrails intentionally block `terraform destroy`. For a disposable
environment, get release owner approval and back up what you need. CI runs
`scripts/ci/check_deploy_safety.py` on every change and has no teardown
bypass. Do the removal on a reviewed teardown branch and update the checker
and its tests in the same change so CI passes; do not merge that branch to
`main` if the repository will deploy a protected environment later. In that
reviewed change:

- Remove the `prevent_destroy` blocks from the six data resources and the
  resource group lock.
- Remove the `azurerm_management_lock.resource_group` resource from
  `infra/terraform/azure/main.tf`.
- Remove the `resource_group_lock` output from
  `infra/terraform/azure/outputs.tf`; it references the deleted resource.
- Update `scripts/ci/check_deploy_safety.py` and its tests for the teardown
  state so the reviewed change passes the deploy safety check.

Apply that reviewed change to delete the lock. Then run
`terraform plan -destroy -out=...` and apply the saved destroy plan. The state
resource group lock is managed by the bootstrap and is not in the Terraform
state; keep it for audit, or remove it manually only after state backup and
approval.

## 7. Troubleshooting

| Symptom | Check |
|---|---|
| Azure login fails | The federated credential subject must be `repo:<owner>/<repo>:environment:aks`; the environment must be `aks`; the issuer must be `https://token.actions.githubusercontent.com` |
| Terraform backend 403 | The deploy principal and any local operator need `Storage Blob Data Contributor` on the state container; the backend needs `use_azuread_auth = true` |
| ACR push 403 | The `AcrPush` assignment may still be propagating; check the ACR scope and the deploy principal object ID |
| AKS `Forbidden` | The `Azure Kubernetes Service RBAC Cluster Admin` assignment may still be propagating; the workflow retries `kubectl get nodes` for five minutes |
| KEDA does not scale | Check the `keda-operator` service account annotations, the KEDA federated credential and the queue role assignments |
| Helm hook fails | Read the migrate and seed Job logs; `--atomic` removes a failed first install and rolls back a failed upgrade |
| Prometheus target is down | Check the headless `*-metrics` Service names, port 9090 and NetworkPolicy ingress from `observability`; the worker target is down while KEDA keeps it at zero |
| Grafana login fails | Read the `grafana-admin` Secret; after changing `grafana.adminPassword`, run `kubectl -n observability rollout restart deployment/grafana` |
| No traces in Jaeger | Check that `otel.endpoint` is not empty; the workflow keeps the `values-aks.yaml` collector URL when `OTEL_ENDPOINT` is unset and rejects external overrides before deploying |
| Certificate is not Ready or HTTP-01 challenge is pending | Confirm the DNS CNAME from `API_HOSTNAME` to `terraform output -raw agc_frontend_fqdn` exists and propagated; inspect `kubectl -n <namespace> describe certificate,order,challenge`; verify the Gateway has the HTTP 80 listener and `alb.networking.azure.io` frontend association |
| Gateway is not Accepted or ALB controller is failing | Check `ALB_CLIENT_ID` equals `terraform output -raw alb_controller_identity_client_id`, the federated subject is `system:serviceaccount:azure-alb-system:alb-controller-sa`, and the identity has Reader on the AKS node resource group, AppGw for Containers Configuration Manager on the app resource group and Network Contributor on the AGC subnet; check `kubectl -n azure-alb-system logs deployment/alb-controller` and `kubectl get gatewayclass azure-alb-external` |
| AGC returns 502 or 504 | Check the Gateway backend Service name/port, API Pod readiness, and that the API NetworkPolicy allows port 8080 from the AGC subnet (`networkPolicy.apiIngressCidrs` from `terraform output -raw agc_subnet_prefix`) |
| WAF blocks a legitimate upload | The WAF body limit is 128 KB and the file upload limit is 40 MB while the app accepts up to 32 MiB; inspect `WebApplicationFirewallPolicy` and the AGC WAF policy settings. `waf_allowed_ip_cidrs` only restricts clients; it does not bypass managed rules. AGC cannot add a rate-limit rule |
| PostgreSQL connection fails | Check the private DNS zone `<BASE>.private.postgres.database.azure.com` is linked to the VNet, the server has public access disabled with no firewall rule, the delegated subnet is correct, and the API connects with `sslmode=require`; resolve the server name from a Pod |
| Existing public PostgreSQL shows a replacement plan | Azure cannot change the server network mode in place; `prevent_destroy` stops the plan. Back up, cut over and restore with runbook section 4.1; do not remove `prevent_destroy` |
| API returns 429 `auth_overloaded` | More than 4 API-key lookups per API replica are in flight or waiting past 2 seconds. Check `auth_overloaded_total` and the `AuthOverloadedHigh` alert, inspect the `4xx` request metric, and set `waf_allowed_ip_cidrs` when the client network is known |
| `Ingest5xxResponsesHigh` fires | Check API and relay logs, AGC health, PostgreSQL/pgBouncer saturation and the `ingest_requests_total{status="5xx"}` rate. If edge diagnostics are enabled, query `AGCAccessLogs` in the edge workspace |
| `PublicCertificateExpirySoon` fires | Check the `cert-manager` scrape target and `kubectl -n <namespace> describe certificate <release>-stratum-api-tls`; confirm the DNS CNAME still points to `agc_frontend_fqdn` and HTTP-01 renewal is not blocked by the WAF allowlist |
| Alertmanager webhook does not deliver | Confirm the `aks` environment secret `ALERT_WEBHOOK_URL` is an HTTPS URL with no spaces, check the `alertmanager-config` Secret and Alertmanager logs, and confirm the receiver endpoint is reachable on TCP 443; verify the URL in the Helm release Secret and rotate it if it leaked |
| Blob request returns 403 | Shared-key access is disabled; the workload must use workload identity with the Blob data role. Check the private endpoint connection, `privatelink.blob.core.windows.net` link and `public_network_access_enabled = false` |
| Budget alert is missing | Set `BUDGET_ALERT_EMAIL` and `MONTHLY_BUDGET_AMOUNT` (at least 1) as repository variables and run the workflow. Check `terraform output -raw budget_name`, the subscription scope and that the deploy identity has subscription budget permission; alert delivery is email only |
| Delete is denied | The application resource group or state resource group has a `CanNotDelete` lock; use the reviewed teardown path in section 6 |
| Rollback check fails | Read the `helm history` error. The latest revision must be `deployed`; an upgrade needs a previous `superseded` revision and a readable manifest |
| Post-deploy smoke fails | The workflow verifies ownership, never auto-rolls back an existing release, and uninstalls only a first install or non-live release that deployed the expected baseline revision. Read the rollback step and port-forward logs, check schema compatibility and use the manual rollback command. Check the seed key and the providers; do not rerun blindly |
| Preflight fails | A repository variable or environment secret is missing; the error names it without printing the value |

## 8. Known limits

- The workflow and bootstrap have not run against Azure. The live evidence is
  still open in ticket 34. AGC TLS/WAF, cert-manager HTTP-01 issuance, private
  endpoints/DNS and zone-redundant PostgreSQL failover are also unverified live.
- There is no image scan before the push.
- PostgreSQL and Blob are reachable only through private access, but both
  private DNS resolution and the zone-redundant database failover have not been
  live-tested. The default `GP_Standard_D2ds_v5` Server uses zones 1 and 2 and
  roughly doubles database compute cost versus a single instance; the region
  must support availability zones. Backup retention defaults to 14 days and can
  be set from 7 to 35 before first apply. There is no read replica.
- The chart uses an AGC Gateway API TLS ingress with WAF, not a port-forward-only
  edge. It requires a manual DNS CNAME from `API_HOSTNAME` to the AGC frontend
  before Let's Encrypt can issue the certificate; the deploy workflow does not
  wait for `Certificate Ready`. AGC WAF supports DRS 2.1 only (no OWASP CRS or
  DRS 2.2) and has no rate-limit rule, so per-tenant application limits remain
  the rate control. Edge diagnostics are opt-in and off by default; when
  enabled, the AGC diagnostic setting sends `TrafficControllerAccessLog` and
  `TrafficControllerFirewallLog` to Log Analytics. Live workspace ingestion and
  AGC table naming have not run against Azure. Client IP allowlisting is empty
  by default. The observability stack still has no Ingress and uses
  emptyDir storage.
- The module creates the VNet and moves AKS into its AKS subnet and PostgreSQL
  into the VNet. Applying it to an existing cluster or public PostgreSQL server
  from before ticket 41 would replace AKS and PostgreSQL, and `prevent_destroy`
  stops the PostgreSQL replacement plan. Use the data-migration procedure in
  runbook section 4.1; do not remove `prevent_destroy` to force replacement.
  This is a first-apply-only change.
- The observability stack uses emptyDir storage. Prometheus metrics and Jaeger
  traces do not survive pod restarts. Alertmanager routes alerts to a default
  receiver with no external notification integration by default. Set the
  optional `ALERT_WEBHOOK_URL` `aks` secret to enable the HTTPS webhook receiver
  and its restricted public egress; webhook delivery and paging ownership are
  not live-tested. The URL is stored in the Alertmanager Secret and Helm release
  Secret, not in git. Grafana, Prometheus and Alertmanager have no
  Ingress; use a port-forward. The observability NetworkPolicies limit
  Pod-to-Pod access; port-forward traffic from the node is still allowed.
- The observability chart has not run against AKS. Live evidence stays open in
  ticket 34 and ticket 39.
- KEDA can ask for 10 workers, but the cluster has two fixed nodes and no
  cluster autoscaler.
- The state account, its blob versioning and 30-day delete retention, the
  OIDC app and the state resource group lock are bootstrap resources, not
  managed by the application Terraform. The local drill in
  [`backup-restore-drill.md`](backup-restore-drill.md) proves the version
  selection and restore steps against Azurite; the live Azure restore is still
  unverified.
- The budget is scoped to the whole subscription. A shared subscription
  includes unrelated spend, and email alerts do not stop spending. The amount
  uses the subscription billing currency.
- The post-deploy smoke creates one document and covers the success path, not
  the malformed-PDF dead-letter path. The rollback path check validates Helm
     history and the previous manifest and runs only after smoke passes; recovery
  runs only when smoke fails. It refuses to overwrite a release revision or
  deployment marker changed by another operator and never automatically rolls
  back an existing release in smoke-failure recovery; it uninstalls only a
  first install or non-live release that deployed the expected baseline
  revision. The deploy command's `--atomic` flag can still roll back a failed
  upgrade before smoke runs, and that rollback does not revert the database
  schema.

- The deploy principal has broad subscription roles. Split plan/apply
  identities and narrow the scope for production.
- The seed key is stored in the Helm release Secret and the seed Job. Delete
  the Job after every deployment, including upgrades; key rotation is parked.
- The workflow always builds a new image for the selected commit. The commit
  SHA tag is not immutable; a rerun of the same commit can overwrite it. Record
  the digest for evidence. Use Helm rollback for an application rollback.

## Related documents

- [AKS and Service Bus runbook](aks-servicebus-runbook.md) — manual
  break-glass path and live verification.
- [ADR-003: Workload Identity](../adr/0003-workload-identity.md) — pod
  identity, not the GitHub deploy identity.
- [Ticket 34](../../.scratch/stratum/issues/34-aks-deployment.md) — live AKS
  evidence.
- [Ticket 38](../../.scratch/stratum/issues/38-github-oidc-deploy.md) — this
  workflow.
- [Ticket 39](../../.scratch/stratum/issues/39-aks-observability.md) — the AKS
  observability stack.
- [Ticket 41](../../.scratch/stratum/issues/41-safe-external-private-access.md)
  — AGC TLS ingress, WAF, private PostgreSQL/Blob access and the database tier
  and zone review.
