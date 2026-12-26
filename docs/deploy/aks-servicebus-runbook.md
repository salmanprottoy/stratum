# Deploy Stratum to AKS with Service Bus

**Status:** Draft, not executed. The automated path is
[`github-oidc-deploy.md`](github-oidc-deploy.md); this manual runbook is the
break-glass path. No AKS cluster, Service Bus namespace or Terraform state
exists for this run. The commands below are a plan. Ticket 41 adds an AGC
Gateway API TLS ingress with WAF and private PostgreSQL/Blob access; none of
those resources, DNS records or certificates have run against Azure.

**Applies to:** chart `0.1.0`, `infra/terraform/azure` and `main` at or after
ticket 41 (chart `0.1.0` plus the post-release chart fixes and the VNet, AGC,
WAF and private-data changes). Record the exact commit you deploy in ticket 34.

**Use this runbook to:** create the Azure resources, push the images, install
KEDA, the ALB Controller, cert-manager and the chart, verify one document end
to end, and roll back.

**Do not use this runbook to:** publish a release, claim production readiness,
or bypass the AGC WAF/API NetworkPolicy. The API is exposed only through the
AGC Gateway API HTTPS listener; the observability stack remains port-forward
only. Do not apply this module over an AKS cluster or public PostgreSQL server
from before ticket 41 without the migration procedure in section 4.1. The plan
replaces AKS and PostgreSQL; `prevent_destroy` stops the PostgreSQL replacement
until that migration is approved.

## 1. Current state

The repository has these assets:

- Terraform creates a `10.20.0.0/16` VNet with AKS, delegated AGC,
  private-endpoint and delegated PostgreSQL subnets; AKS with OIDC and
  workload identity; ACR; Service Bus; a private storage account with a blob
  private endpoint and DNS; a General Purpose zone-redundant PostgreSQL 17
  server with private DNS; the AGC frontend, WAF policy, ALB controller
  identity and role assignments; three app/KEDA user-assigned identities and
  federated credentials; and the data-plane role assignments.
- The chart has an API, a relay with a sweeper, a worker, a migration hook, a
  seed hook, a ScaledObject, a PodDisruptionBudget and NetworkPolicies, plus an
  optional AGC Gateway API TLS ingress (`Gateway`, HTTPRoutes, cert-manager
  Issuer/Certificate and WAF policy) enabled by `values-aks.yaml`. Containers
  use numeric non-root user IDs.
- CI runs `terraform fmt -check`, `terraform init -backend=false`,
  `terraform validate`, the Terraform secret policy check, the private-access
  guardrail check, `helm lint`, an AKS values render and the AKS render checks.
  `.terraform-version` pins Terraform 1.15.8 for CI and version managers that
  read it.
- Terraform also creates a monthly Azure subscription budget alert, a
  `CanNotDelete` lock on the application resource group, and
  `prevent_destroy` lifecycles for the data services and the lock. The
  bootstrap adds a `CanNotDelete` lock to the state resource group and
  enables blob versioning and 30-day blob delete retention on the state
  account.
- The observability chart in `infra/observability` deploys the OpenTelemetry
  collector, Jaeger, Prometheus with the SLO and public edge alert rules,
  cert-manager scraping, Alertmanager and Grafana with the Stratum pipeline
  dashboard. Alertmanager has an opt-in HTTPS webhook receiver; the default
  receiver is a no-op. Terraform has an opt-in Log Analytics workspace and AGC
  diagnostic setting for access and WAF firewall logs, off by default.
- The manual `deploy` workflow in `.github/workflows/deploy.yml` builds and
  pushes both images, applies Terraform with remote state, installs the
  observability stack, KEDA, the AGC ALB Controller client-side 1.13.1 and
  cert-manager v1.19.3, and deploys the chart. It requires `API_HOSTNAME` and
  `ACME_EMAIL` and creates the edge and private-access resources. It records the pre-deploy
  release state, parses the deployed revision from the Helm upgrade output,
  runs a post-deploy smoke test through port-forwards, and guards recovery by
  deployment-marker and revision ownership (re-checked immediately before
  uninstall, but not atomic with it) plus a compute-validated job time budget.
  It never automatically rolls back an existing release in smoke-failure
  recovery; it uninstalls only a first install or non-live release that
  deployed the expected baseline revision. Helm has no compare-and-set
  operation, so operators must freeze deploys, rollbacks, uninstalls and manual
  release changes from before baseline capture through recovery. After smoke
  passes it checks the Helm rollback path. It has
  not run against Azure.

These gaps block a first run:

- `values-aks.yaml` has placeholder ACR, Service Bus, storage and identity
  values, plus placeholder `ingress.hostname`, `ingress.alb.id`,
  `ingress.alb.frontendName`, `ingress.tls.acmeEmail` and
  `ingress.waf.policyId` and the AGC CIDR in `networkPolicy.apiIngressCidrs`.
  The database URL is empty.
- The workflow can push images, but it has not run. The manual path still
  needs a push.
- Terraform has a partial `azurerm` backend. The state account, OIDC app and
  backend config come from the bootstrap in
  [`github-oidc-deploy.md`](github-oidc-deploy.md). The state contains the
  PostgreSQL admin password.
- PostgreSQL and Blob are configured for private access (delegated
  PostgreSQL subnet, private endpoint for Blob, private DNS zones and no
  public network path). None of it has run against Azure, and the default
  `GP_Standard_D2ds_v5` zone-redundant HA server needs a region with
  availability zones and costs about double the compute of a single instance.
- The cluster has two fixed nodes and no cluster autoscaler. KEDA can ask for
  10 workers, but 10 may not fit.
- Terraform does not install KEDA, the AGC ALB Controller, cert-manager or
  the Gateway API CRDs. The deploy workflow installs them; sections 7 and 7.2
  are the manual path. Terraform creates the KEDA and ALB controller identities
  and federated credentials only.
- The chart puts the database URL and the provider API keys in a Kubernetes
  Secret. It does not use Key Vault or External Secrets.
- The API chart renders AGC Gateway API ingress resources when
  `ingress.enabled` is true (as in `values-aks.yaml`). The certificate needs a
  manual DNS CNAME to the AGC frontend before cert-manager can issue it. The
  observability stack still has no Ingress, and smoke still uses port-forwards.
- The module creates the VNet and moves AKS into the AKS subnet and PostgreSQL
  into the VNet. Applying it to an existing cluster or public PostgreSQL server
  from before ticket 41 would replace AKS and PostgreSQL; this is a
  first-apply-only change (section 4.1).
- The Service Bus adapter and native DLQ admin have unit tests and local
  emulator contract tests only. This run is its first live Azure test.
- The live Service Bus DLQ list and replay path has not run against Azure. Use
  section 10.2 to inspect and replay dead letters; the portal remains a
  fallback.
- The Terraform provider lock file is ignored by git, so `terraform init` can
  select a different `azurerm` version in `>= 4.39.0, < 5.0.0` or `azapi`
  version in `>= 2.0.0, < 3.0.0`. Record the versions you use.

### Decisions to make before step 4

| Decision | State in the repo | Choose before the run |
|---|---|---|
| Terraform state | Remote backend (bootstrap) | Use the bootstrap state account and backend config |
| PostgreSQL access | Private delegated subnet and private DNS; no public access or firewall rule | Keep the defaults and use a region with availability zones; the connection is direct with `sslmode=require` |
| Database tier and zones | `GP_Standard_D2ds_v5`, zone-redundant HA in zones 1 and 2, 14-day backups | Accept the cost and zone requirement, or override `postgres_sku_name`, `postgres_primary_zone`, `postgres_standby_zone` and `postgres_backup_retention_days` before first apply; Burstable is rejected |
| Public API | AGC Gateway API TLS ingress with WAF | Set `API_HOSTNAME` and `ACME_EMAIL`, apply, then create a DNS CNAME to `agc_frontend_fqdn`; no port-forward-only mode in AKS values |
| WAF client allowlist | Empty (all clients pass through managed rules) | Add `waf_allowed_ip_cidrs` in tfvars before apply if the approved deployment restricts client IPs; the `/.well-known/acme-challenge/` path stays exempt for HTTP-01; the GitHub workflow uses Terraform defaults, not `deploy.local.tfvars` |
| Observability | `infra/observability` chart; collector URL in `values-aks.yaml`; no-op default Alertmanager receiver | Install the chart before the app chart (section 7.1); optionally pass `alertmanager.webhook.url` for HTTPS paging |
| Edge diagnostics | Off by default | Enable `enable_edge_diagnostics` only when Log Analytics ingestion and retention cost are approved; WAF logs come from the AGC traffic controller categories, not the WAF policy resource. Disabling later creates a destroy plan, so use the reviewed manual path to remove it |
| Worker capacity | KEDA max 10, two nodes | Set a max that fits, or enable node autoscaling |
| Providers | OpenAI in the AKS values | Use `fake` for the first infrastructure run, or set keys and a cost cap |
| Images | Not pushed | Push `0.1.0` to ACR and record both digests |
| Image scan | None recorded | Run Trivy before the push if policy requires it |
| Seed key | Empty | Set a random key for the first tenant |

Do not continue past a row that the release owner has not approved.

## 2. Required values

### 2.1 Terraform inputs

The example names use `name_prefix = "stratum"` and `environment = "dev"`.
Change both only before the first apply. A later change renames every
resource.

| Variable | Required | Default | Value for this run |
|---|---|---|---|
| `subscription_id` | Yes | none | Target subscription ID |
| `postgres_admin_password` | Yes | none | Random password from a secret store |
| `name_prefix` | No | `stratum` | `stratum` |
| `environment` | No | `dev` | `dev` |
| `location` | No | `westeurope` | Region with AKS and PostgreSQL quota |
| `namespace` | No | `stratum` | `stratum` |
| `release_name` | No | `stratum` | `stratum` |
| `postgres_admin_login` | No | `stratumadmin` | `stratumadmin` |
| `postgres_sku_name` | No | `GP_Standard_D2ds_v5` | General Purpose SKU; Burstable is rejected and zone-redundant HA requires General Purpose |
| `postgres_primary_zone` | No | `1` | Primary availability zone; the region must support availability zones |
| `postgres_standby_zone` | No | `2` | Standby zone; must differ from the primary zone |
| `postgres_backup_retention_days` | No | `14` | Backup retention in days, 7 to 35 |
| `waf_allowed_ip_cidrs` | No | `[]` | Optional client CIDR allowlist; non-empty adds a negated `RemoteAddr` `IPMatch` block rule except for `RequestUri` beginning with `/.well-known/acme-challenge/`; listed clients still pass through managed rules |
| `enable_edge_diagnostics` | No | `false` | Opt-in AGC diagnostics: creates a Log Analytics workspace and an AGC diagnostic setting for `TrafficControllerAccessLog` and `TrafficControllerFirewallLog`; leave false to avoid extra cost |
| `edge_diagnostics_retention_days` | No | `30` | Log Analytics retention in days, 30 to 730, when edge diagnostics are enabled |
| `edge_diagnostics_daily_quota_gb` | No | `1` | Daily Log Analytics ingestion cap in GB; `-1` removes the cap |
| `monthly_budget_amount` | No | `100` | Approved monthly subscription budget amount; minimum 1 |
| `budget_alert_email` | Yes | none | Approved email mailbox for budget alerts |
| `tags` | No | project and owner | Add cost and owner tags |

`namespace` and `release_name` are not only labels. They form the federated
credential subjects:

```text
system:serviceaccount:stratum:stratum-stratum-api
system:serviceaccount:stratum:stratum-stratum-worker
```

The KEDA subject is fixed:

```text
system:serviceaccount:kube-system:keda-operator
```

Install KEDA in `kube-system` to match it. The KEDA install guide uses the
`keda` namespace. A KEDA install in `keda` cannot read the queue with this
Terraform.

The PostgreSQL password must have 8 to 128 characters and 3 of these 4
classes: uppercase, lowercase, digits and symbols. Do not use `admin`,
`administrator`, `root` or `azure_superuser` as the login.

`budget_alert_email` is required. Ask the release owner for the alert mailbox.
The Terraform budget covers the whole subscription, so shared subscriptions
aggregate spend. The budget sends email alerts only and does not stop spend.
The application resource group lock and `prevent_destroy` lifecycles are
intentional; section 11.4 covers the reviewed teardown path.

Network CIDRs are locals in `infra/terraform/azure/main.tf`: VNet
`10.20.0.0/16`, AKS `10.20.0.0/20`, AGC `10.20.16.0/24` (delegated to
`Microsoft.ServiceNetworking/trafficControllers`), private endpoints
`10.20.17.0/24` and PostgreSQL `10.20.18.0/24` (delegated to
`Microsoft.DBforPostgreSQL/flexibleServers`). Change them only before the first
apply and never overlap the AKS service CIDR or each other. The module creates
the VNet; applying it to resources from before ticket 41 would replace AKS and
the public PostgreSQL server (section 4.1).

Run these commands from the repository root. Put the values in a local file.
The file name matches the ignored `*.local.tfvars` pattern:

```bash
cat > infra/terraform/azure/deploy.local.tfvars <<'EOF'
subscription_id = "REPLACE_WITH_SUBSCRIPTION_ID"
name_prefix     = "stratum"
environment     = "dev"
location        = "westeurope"
namespace       = "stratum"
release_name    = "stratum"
postgres_admin_login = "stratumadmin"
budget_alert_email = "REPLACE_WITH_APPROVED_ALERT_EMAIL"
EOF
```

Keep the password out of the file. Read it into an environment variable:

```bash
read -r -s -p "PostgreSQL admin password: " TF_VAR_postgres_admin_password
export TF_VAR_postgres_admin_password
```

Terraform reads `TF_VAR_postgres_admin_password` automatically. The value
stays out of shell history and out of the tfvars file.

### 2.2 Authoritative mapping

This is the only table that maps a Terraform output or an operator choice to
an Azure value and a Helm key. Fill each key once in the private values file.
The `Secret` column says where the value is stored.

| Helm key | Source | Secret | Value |
|---|---|---|---|
| `images.api.repository` | `acr_login_server` output | No | `<output>/stratum/ingest-api` |
| `images.worker.repository` | `acr_login_server` output | No | `<output>/stratum/ai-worker` |
| `images.api.tag`, `images.worker.tag` | Release decision | No | `0.1.0`; use a tag, not a digest |
| `database.url` | `postgres_fqdn` output and the password from section 2.1 | Chart Secret | `postgres://<login>:<encoded-password>@<output>:5432/stratum?sslmode=require` |
| `broker.servicebus.fqdn` | `servicebus_namespace` output | No | `<output>.servicebus.windows.net` |
| `broker.servicebus.namespace` | `servicebus_namespace` output | No | `<output>`, short name only |
| `broker.servicebus.queue` | Terraform queue | No | `documents` |
| `storage.accountUrl` | `storage_account` output | No | `https://<output>.blob.core.windows.net` |
| `storage.container` | Terraform container | No | `documents` |
| `workloadIdentity.apiClientId` | `api_identity_client_id` output | No | API client ID |
| `workloadIdentity.workerClientId` | `worker_identity_client_id` output | No | Worker client ID |
| `workloadIdentity.kedaClientId` | `keda_identity_client_id` output | No | KEDA client ID |
| `embedding.provider` | Run decision | No | `openai` or `fake` |
| `embedding.baseUrl`, `embedding.model` | Run decision | No | `https://api.openai.com/v1`, `text-embedding-3-small` |
| `embedding.apiKey` | OpenAI key | Chart Secret | Key; empty only when the provider is `fake` |
| `llm.provider` | Run decision | No | `openai` or `fake` |
| `llm.baseUrl`, `llm.model` | Run decision | No | `https://api.openai.com/v1`, `gpt-4o-mini` |
| `llm.apiKey` | OpenAI key | Chart Secret | Key; empty only when the provider is `fake` |
| `otel.endpoint` | `values-aks.yaml` default | No | `http://otel-collector.observability.svc.cluster.local:4317`; leave the default |
| `seed.enabled` | First-run decision | No | `true` |
| `seed.tenantSlug` | Operator | No | `demo` |
| `seed.apiKey` | Random key | Helm release Secret; Seed Job | Random `sk_stratum_` key; not in the chart Secret |
| `keda.maxReplicas` | Capacity decision | No | A number that fits the node pool |
| `ingress.enabled` | `values-aks.yaml` | No | `true` (base chart and kind default to `false`) |
| `ingress.hostname` | `API_HOSTNAME` | No | Lowercase DNS hostname with at least one dot, no scheme, port or path |
| `ingress.alb.id` | `agc_id` output | No | AGC ARM resource ID |
| `ingress.alb.frontendName` | `agc_frontend_name` output | No | AGC frontend name |
| `ingress.tls.acmeEmail` | `ACME_EMAIL` | No | Approved mailbox for Let's Encrypt notices |
| `ingress.tls.acmeServer` | `values-aks.yaml` | No | Let's Encrypt production ACME URL; keep it |
| `ingress.waf.policyId` | `waf_policy_id` output | No | WAF policy ARM resource ID |
| `networkPolicy.apiIngressCidrs` | `agc_subnet_prefix` output | No | `["<output>"]` (the AGC subnet CIDR) |

Leave `api.replicas` at `2` and `worker.replicas` at `0`. KEDA owns the
worker count. Keep `broker.backend: servicebus`, `storage.backend: azure` and
`workloadIdentity.enabled: true`.

The chart renders each image as `repository:tag`. Record the image digests
from section 6 as evidence; do not put a digest in the tag field.

The chart writes `database.url`, `embedding.apiKey` and `llm.apiKey` into the
`stratum-stratum-env` Kubernetes Secret. The pre-install migrate hook also
reads `database.url` directly from the values file, because the env Secret
does not exist when the hook runs. The chart does not store `seed.apiKey`; the
seed Job takes that key as an argument, and Helm stores the values file in its
release Secret. The Azure workload identity covers Blob, Service Bus and KEDA.
It does not cover PostgreSQL or the LLM provider. Terraform also creates a
separate ALB controller identity and federated credential; the application
pods do not use it. The ingress Issuer account key and TLS certificate are
Kubernetes Secrets created in the release namespace by cert-manager, not Helm
values. `API_HOSTNAME` still needs a manual DNS CNAME to
`agc_frontend_fqdn` before the certificate can be issued.

`broker.servicebus.fqdn` takes the full host name. KEDA reads
`broker.servicebus.namespace` and needs the short name only. There is no
PgBouncer in the Azure module. The pods connect to PostgreSQL directly.

`sslmode=require` encrypts the connection but does not verify the server
certificate. If the images trust the Azure CA, use `verify-full` and record
that choice.

If the password has `@`, `:`, `/`, `?` or `#`, encode it before you build
`database.url`:

```bash
python3 -c 'import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1], safe=""))' "$TF_VAR_postgres_admin_password"
```

Generate the seed key:

```bash
SEED_API_KEY="sk_stratum_$(openssl rand -hex 32)"
printf '%s\n' "$SEED_API_KEY"
```

Set `seed.apiKey` to this value. If it is empty, the seed command generates a
key and prints it only in the Job log. Set it yourself so you can test the
API. The key is a secret. Keep it out of the repository.

## 3. Preflight

Check the tools:

```bash
az version
terraform version
kubectl version --client
helm version
docker version --format '{{.Server.Version}}'
```

Terraform must be 1.9.0 or later. `.terraform-version` pins 1.15.8 for version
managers that read it (such as tfenv or asdf), and CI reads the same file. Helm
must be 3.16 or later.

Log in and select the subscription:

```bash
az login
export SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
az account set --subscription "$SUBSCRIPTION_ID"
export TENANT_ID="$(az account show --query tenantId -o tsv)"
az account show --query "{name:name,id:id,tenantId:tenantId}" -o table
```

The operator needs `Contributor` and `User Access Administrator` on the
subscription, or `Owner`, plus permission to create subscription budgets
(`Microsoft.Consumption/budgets/write`, for example `Cost Management
Contributor`). Terraform creates role assignments and federated credentials.
Neither role grants AKS data-plane access or ACR push access by default.
Section 5 and section 6 cover those two checks.

Check the resource providers:

```bash
for ns in Microsoft.ContainerService Microsoft.ContainerRegistry \
  Microsoft.ServiceBus Microsoft.Storage Microsoft.DBforPostgreSQL \
  Microsoft.Consumption Microsoft.Authorization Microsoft.Network \
  Microsoft.NetworkFunction Microsoft.ServiceNetworking; do
  printf '%s ' "$ns"
  az provider show --namespace "$ns" --query registrationState -o tsv
done
```

Every provider must print `Registered`. If one does not, register it:

```bash
az provider register --namespace Microsoft.ContainerService
```

Check that the names are free. Storage account names are global.

Set `BASE` to `name_prefix` plus `environment`, lowercased and with no
non-alphanumeric characters. This example uses `stratum` and `dev`:

```bash
export BASE="stratumdev"
export ACR_NAME="${BASE:0:50}"
export STORAGE_ACCOUNT="${BASE:0:24}"

az acr check-name --name "$ACR_NAME" --query nameAvailable -o tsv
az storage account check-name --name "$STORAGE_ACCOUNT" --query nameAvailable -o tsv
```

Both must print `true` for a fresh deployment. If one prints `false`, choose a
different `name_prefix` or `environment` before the apply. An existing
deployment that reuses its own `name_prefix` and `environment` skips the
name-availability gate and must confirm ownership of both names instead
(section 4.1). A `false` result for names owned by another deployment still
stops the run.

Set the API hostname and ACME email for the chart values and DNS record:

```bash
export API_HOSTNAME="<lowercase API hostname, e.g. api.stratum.example.com>"
export ACME_EMAIL="<approved mailbox for Let's Encrypt notices>"
printf '%s' "$API_HOSTNAME" | \
  grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$'
printf '%s' "$ACME_EMAIL" | \
  grep -Eq '^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$'
```

Both `grep` commands must exit 0. The hostname needs a CNAME record to
`terraform output -raw agc_frontend_fqdn` after apply; Terraform does not
manage your external DNS zone.

Exit criteria:

- All tools meet the minimum version.
- The account and tenant are the intended ones.
- All ten providers are registered.
- Both names are available (fresh deployment), or an existing deployment
  confirms it owns both names.
- `API_HOSTNAME` and `ACME_EMAIL` are set and valid.
- The release owner approved the decision table.

## 4. Plan the infrastructure

Before a plan that follows a workflow deployment, export
`AZURE_DEPLOY_PRINCIPAL_OBJECT_ID` to the workflow principal's object ID (the
repository variable of the same name). An empty `deploy_principal_id` makes the
plan remove the workflow's `AcrPush` and AKS cluster-admin assignments. The
operator's Azure CLI identity also needs `Storage Blob Data Contributor` on the
state container; the bootstrap grants that role only to the deploy principal.
The command block below sets the Terraform input and grants the signed-in
operator that role once.

```bash
umask 077
cd infra/terraform/azure
export SUBSCRIPTION_ID="${SUBSCRIPTION_ID:-$(az account show --query id -o tsv)}"
export TF_STATE_RESOURCE_GROUP="REPLACE_WITH_STATE_RESOURCE_GROUP"
export TF_STATE_STORAGE_ACCOUNT="REPLACE_WITH_STATE_STORAGE_ACCOUNT"
export TF_STATE_CONTAINER="tfstate"
export TF_STATE_KEY="stratum/azure.tfstate"
export TF_VAR_deploy_principal_id="${AZURE_DEPLOY_PRINCIPAL_OBJECT_ID:-}"
OPERATOR_OBJECT_ID="$(az ad signed-in-user show --query id -o tsv)"
STATE_CONTAINER_ID="/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${TF_STATE_RESOURCE_GROUP}/providers/Microsoft.Storage/storageAccounts/${TF_STATE_STORAGE_ACCOUNT}/blobServices/default/containers/${TF_STATE_CONTAINER}"
if [ -z "$(az role assignment list \
  --assignee "$OPERATOR_OBJECT_ID" \
  --scope "$STATE_CONTAINER_ID" \
  --role "Storage Blob Data Contributor" \
  --query '[].id' -o tsv)" ]; then
  az role assignment create \
    --assignee-object-id "$OPERATOR_OBJECT_ID" \
    --assignee-principal-type User \
    --role "Storage Blob Data Contributor" \
    --scope "$STATE_CONTAINER_ID" \
    --output none
fi
terraform fmt -check -recursive
terraform init -backend=false
terraform validate
terraform init \
  -backend-config="resource_group_name=$TF_STATE_RESOURCE_GROUP" \
  -backend-config="storage_account_name=$TF_STATE_STORAGE_ACCOUNT" \
  -backend-config="container_name=$TF_STATE_CONTAINER" \
  -backend-config="key=$TF_STATE_KEY"
terraform plan -var-file=deploy.local.tfvars -out=/tmp/stratum.tfplan
terraform show -no-color /tmp/stratum.tfplan > /tmp/stratum-tfplan.txt
```

Use the state values printed by the bootstrap. Leave
`AZURE_DEPLOY_PRINCIPAL_OBJECT_ID` empty for a standalone manual deployment;
there is no workflow deploy principal to preserve. The backend uses Entra ID
auth; `terraform init` needs an Azure CLI login or the OIDC environment
variables.

Check the plan:

- The first apply adds the resource group, `10.20.0.0/16` VNet and the AKS,
  AGC, private-endpoint and PostgreSQL subnets, AKS, ACR, Service Bus, private
  storage with a Blob private endpoint and DNS, private General Purpose
  zone-redundant PostgreSQL with private DNS, the AGC frontend and WAF policy,
  the ALB controller identity and role assignments, three app/KEDA identities
  and federated credentials, the data-plane role assignments, the subscription
  budget, the application resource group lock and the `prevent_destroy`
  protections. Check for unexpected destroys or replacements.
- AKS is in the module VNet (`vnet_subnet_id` is the AKS subnet). Applying this
  module to a cluster created before ticket 41 shows an AKS replacement in the
  plan; stop and plan a migration or accept a recreated cluster.
- PostgreSQL is VNet-integrated from ticket 41 (`delegated_subnet_id` set,
  private DNS and no public access). Azure cannot change an existing public
  server's network mode in place, so applying this module to a public server
  from before ticket 41 shows a PostgreSQL replacement in the plan. The server
  has `prevent_destroy = true`, so the plan stops before any change. Do not
  remove `prevent_destroy` to force replacement; use the data-migration
  procedure in section 4.1.
- The plan includes one `azurerm_consumption_budget_subscription` with three
  enabled notifications to the approved `budget_alert_email`, and one
  `azurerm_management_lock` with `lock_level = "CanNotDelete"`. A plan that
  destroys or replaces a configured data service fails because of
  `prevent_destroy`. The removed legacy `azurerm_storage_container.documents`
  address is not protected after removal from configuration; handle an existing
  state with the container migration step below before apply. Stop, correct or
  revert any other Terraform change, and review a new plan; a Helm rollback
  does not change the Terraform configuration. If replacement is intentional,
  require a separately approved data migration or teardown.
- AKS shows `oidc_issuer_enabled = true`,
  `workload_identity_enabled = true` and Azure RBAC enabled.
- The Service Bus queue shows `max_delivery_count = 3`,
  `lock_duration = "PT5M"`, `dead_lettering_on_message_expiration = true` and
  `default_message_ttl = "P30D"`.
- The PostgreSQL extension allowlist is `VECTOR`.
- The Service Bus namespace keeps SAS authentication at its provider default
  (`local_auth_enabled = true`). The plan creates no Service Bus authorization
  rule, storage account key or SAS resource, and the pods use workload
  identity.
- The PostgreSQL admin password is the only operator-supplied secret in the
  plan. The plan marks it sensitive. The state file will contain it.
- The PostgreSQL server has `public_network_access_enabled = false`, the
  delegated PostgreSQL subnet, a linked private DNS zone
  (`<base>.private.postgres.database.azure.com`), no firewall rule,
  `require_secure_transport = ON`, `GP_Standard_D2ds_v5` SKU, primary zone 1,
  zone-redundant HA with standby zone 2, storage auto-grow and 14-day backups.
- Blob has public network access and shared-key access disabled, nested public
  items disabled, a private `documents` container, a `blob` private endpoint in
  the private-endpoint subnet and a linked `privatelink.blob.core.windows.net`
  zone. The container is created through ARM with
  `azapi_resource.documents_container` (`publicAccess = "None"`), not
  `azurerm_storage_container`, so the Terraform runner does not call the
  disabled Blob data-plane endpoint.
- The documents container moved from `azurerm_storage_container.documents`
  (Blob data plane) to `azapi_resource.documents_container` (ARM). If an
  existing state still holds the old address, the plan shows a destroy for that
  address and a create for the new one. Stop. On an existing deployment that is
  approved to continue, retire the old address without deleting the Azure
  container, then import the container into the new address and review a new
  plan:

  ```bash
  terraform state rm azurerm_storage_container.documents
  terraform import -var-file=deploy.local.tfvars azapi_resource.documents_container \
    "/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/rg-${BASE}/providers/Microsoft.Storage/storageAccounts/${STORAGE_ACCOUNT}/blobServices/default/containers/documents"
  ```

  Fresh deployments skip this migration. Do not apply while the old address is
  still in state. `terraform import` reads the approved variables from
  `deploy.local.tfvars`; keep the exported `TF_VAR_postgres_admin_password` in
  the shell, because the configuration reads that variable too.
- The AGC frontend, security policy and WAF policy are created with
  Prevention mode, `Microsoft_DefaultRuleSet` 2.1 only, request body checks,
  a 128 KB request body limit, a 40 MB file upload limit and an optional
  negated `RemoteAddr` `IPMatch` block rule when `waf_allowed_ip_cidrs` is
  non-empty. The block rule exempts `RequestUri` beginning with
  `/.well-known/acme-challenge/` for HTTP-01 certificate validation. AGC has
  no WAF rate-limit rule.
- The ALB controller identity has a federated credential for
  `system:serviceaccount:azure-alb-system:alb-controller-sa` and three role
  assignments: Reader on the AKS node resource group, AppGw for Containers
  Configuration Manager on the application resource group and Network
  Contributor on the AGC subnet.
- Subnet prefixes do not overlap the AKS service CIDR or each other: AKS
  `10.20.0.0/20`, AGC `10.20.16.0/24`, private endpoints `10.20.17.0/24`,
  PostgreSQL `10.20.18.0/24`. Record any change to these locals in the plan.
- The AKS node pool is two `Standard_D2s_v5` nodes. It is not autoscaling.
- The `azurerm` and `azapi` provider versions in the plan match the versions
  you intend to record.

Record the resource types and check for static-secret resources without
printing secret values:

```bash
terraform show -json /tmp/stratum.tfplan | python3 -c '
import json, sys
plan = json.load(sys.stdin)
changes = plan.get("resource_changes", [])
types = sorted({c["type"] for c in changes})
bad = [
    c["address"]
    for c in changes
    if "authorization_rule" in c["type"] or c["type"].endswith("_sas")
]
print("resource types:", ", ".join(types))
print("static secret resources:", bad)
assert not bad
'
grep -n 'administrator_password' /tmp/stratum-tfplan.txt
```

Expected: no resource type contains `authorization_rule` or ends in `_sas`,
and the password line shows `(sensitive value)`. Do not print the JSON plan or
the JSON outputs; they contain sensitive values. These checks with the plan
close the open check in [ticket 27](../../.scratch/stratum/issues/27-terraform.md).

Do not change `deploy.local.tfvars` between this plan and the apply. A changed
value needs a new plan and a new approval.

The GitHub deploy workflow does not load `deploy.local.tfvars`; it uses
Terraform defaults. A later workflow apply reverts an override that exists only
in this local file. Put settings that a workflow deployment must keep in
reviewed Terraform defaults or an input the workflow passes. The workflow also
stops before apply if the saved plan has any delete or replacement action, so
an approved replacement or migration uses this manual runbook path.

### 4.1 Existing deployments from before ticket 41

An existing deployment that reuses its own `name_prefix` and `environment` owns
the `base` names, so the section 3 name check prints `false` for the ACR and
the storage account. For an existing deployment this is expected: it skips the
name-availability gate and confirms ownership instead:

```bash
az acr show --name "$ACR_NAME" --query id -o tsv
az storage account show --name "$STORAGE_ACCOUNT" \
  --query "{id:id,resourceGroup:resourceGroup}" -o json
```

The ACR and storage account must belong to the existing deployment in the
approved subscription. Stop if another owner holds either name. A fresh
deployment must still pass the `nameAvailable` check.

The module moves AKS into the module VNet and changes PostgreSQL from public
access to VNet integration. Terraform cannot apply either change in place:

- **AKS:** the cluster moves into the module VNet, so Terraform replaces it.
  The old cluster's in-cluster data and Helm release history are lost with it;
  the new cluster gets a first install.
- **PostgreSQL:** the existing public server cannot become VNet-integrated in
  place, so the plan shows a PostgreSQL replacement. Because
  `azurerm_postgresql_flexible_server.main` has `prevent_destroy = true`, the
  plan fails before it can change anything.

Do not remove `prevent_destroy` to force either replacement. For an approved
existing deployment, migrate the PostgreSQL data before the cutover:

1. Freeze writes and verify a quiet queue. Scale the API to zero to stop new
   uploads, then pause the worker ScaledObject with the section 11.2 pause
   annotation before you scale the worker down; KEDA can start workers again
   while messages remain queued:

   ```bash
   kubectl -n stratum scale deployment/stratum-stratum-api --replicas=0
   kubectl -n stratum annotate scaledobject stratum-stratum-worker \
     autoscaling.keda.sh/paused=true --overwrite
   kubectl -n stratum scale deployment/stratum-stratum-worker --replicas=0
   kubectl -n stratum scale deployment/stratum-stratum-relay --replicas=0
   ```

   Wait until `kubectl -n stratum get pods` shows no API, relay or worker Pods.
   Wait at least 5 minutes after the last worker Pod stops so any Service Bus
   lock it held expires; no Pod remains to renew a lock or acknowledge a
   delivery after that. Record the queue counters:

   ```bash
   az servicebus queue show -g "rg-${BASE}" --namespace-name "sb-${BASE}" \
     --name documents \
     --query "countDetails.{active:activeMessageCount,deadLetter:deadLetterMessageCount,scheduled:scheduledMessageCount}" \
     -o json
   ```

   Record the queue counts and the row counts for `tenants`, `documents`,
   `document_chunks` and `outbox`. Active messages stay in Service Bus for the
   new worker. No old worker can finish a delivery and acknowledge it after
   the dump.
2. Take a logical backup from a host that can reach the old public server and
   verify it restores into a throwaway PostgreSQL 17 server with `pgvector`:

   ```bash
   pg_dump --format=custom --no-owner --no-acl \
     --dbname="postgresql://<login>:<encoded-password>@<old-fqdn>:5432/stratum?sslmode=require" \
     --file=stratum-before-private.dump
   ```

   Check that the throwaway restore succeeds and the row counts match. Keep
   the dump in the approved secret store. The old server's automated backups
   are deleted with the server, so keep the verified dump until the new server
   has its own backups. Before a live run, `make test-drill` in
   [`backup-restore-drill.md`](backup-restore-drill.md) exercises these exact
   flags against throwaway PostgreSQL 17 and Azurite containers, together with
   Blob restore consistency and Terraform state version recovery.
3. Prepare the reviewed migration change. Keep `prevent_destroy` in the module
   and keep the container state migration from the plan review list. With
   release-owner approval:
   - Back up the application resource group `CanNotDelete` lock, then remove
     only that lock for the cutover window. The lock covers the old AKS cluster
     and the old PostgreSQL server, so neither can be deleted while it exists:

     ```bash
     az lock show --name "lock-${BASE}-rg" --resource-group "rg-${BASE}" \
       > /tmp/stratum-lock-backup.json
     az lock delete --name "lock-${BASE}-rg" --resource-group "rg-${BASE}"
     ```

   - Retire the old AKS AcrPull assignment while the lock is absent and the old
     cluster still exists. `azurerm_role_assignment.aks_acr_pull` replaces
     because the new cluster has a new kubelet identity, and an Azure
     resource-group `CanNotDelete` lock also blocks deletion of role
     assignments. Remove it from state and delete it out of band:

     ```bash
     export OLD_KUBELET_ID="$(az aks show -g "rg-${BASE}" -n "aks-${BASE}" \
       --query identityProfile.kubeletidentity.objectId -o tsv)"
     terraform state rm azurerm_role_assignment.aks_acr_pull
     az role assignment delete --assignee "$OLD_KUBELET_ID" --role AcrPull \
       --scope "$(az acr show -g "rg-${BASE}" -n "$ACR_NAME" --query id -o tsv)"
     ```

     Delete the assignment before the old cluster because its kubelet identity
     is removed with the cluster. The new plan recreates the assignment for
     the new kubelet identity. The `azurerm_federated_identity_credential`
     resources update in place to the new OIDC issuer; the recreated lock
     allows creates and updates but not deletes.
   - Remove the old `azurerm_kubernetes_cluster.main`,
     `azurerm_postgresql_flexible_server.main`,
     `azurerm_postgresql_flexible_server_database.stratum`,
     `azurerm_postgresql_flexible_server_configuration.pgvector` and
     `azurerm_postgresql_flexible_server_configuration.require_secure_transport`
     resources from Terraform state, then delete the old AKS cluster and the old
     public PostgreSQL server out of band. The old cluster's Helm releases are
     deleted with it.
   - Retire and import the `documents` container state address as shown in the
     plan review list so the existing Blob data stays in place.
   - If the cutover stops after the lock is removed and before the approved
     apply recreates it (approval is withheld, the plan fails, the apply fails
     before it creates the lock, or the work is interrupted), restore the
     resource group lock before you leave:

     ```bash
     az lock create --name "lock-${BASE}-rg" --resource-group "rg-${BASE}" \
       --lock-type CanNotDelete \
       --notes "Stratum deployment guardrail (ticket 34): remove only through a reviewed teardown."
     az lock show --name "lock-${BASE}-rg" --resource-group "rg-${BASE}" \
       --query "properties.level" -o tsv
     ```

     Expected: `CanNotDelete`. Record the stopped cutover and the restored lock
     in ticket 34.

   The recreated `azurerm_management_lock.resource_group` cannot block the old
   resources or the old AcrPull assignment because they are already deleted
   before the apply. If the deployment cannot accept this downtime, create the
   replacement server first under a temporary distinct name in a separately
   reviewed configuration, switch to it, and retire the old server afterwards.
4. Run a new plan and get approval for it; do not apply the earlier plan that
   stopped at `prevent_destroy`:

   ```bash
   terraform plan -var-file=deploy.local.tfvars -out=/tmp/stratum.tfplan
   terraform show -no-color /tmp/stratum.tfplan > /tmp/stratum-tfplan.txt
   ```

   The reviewed plan creates the new VNet, AKS cluster, private PostgreSQL
   server, AGC/WAF edge and identities, recreates the missing application
   resource group lock and the AcrPull assignment, and shows no destroy for
   the removed resources. It must also show no replacement of a role
   assignment or other resource that the recreated lock would block. Apply it
   only after approval with section 5.
5. After the approved manual apply creates the private server, restore the
   dump from a host inside the VNet or from a Job in the cluster, because the
   new server has no public endpoint:

   ```bash
   pg_restore --no-owner --no-acl \
     --dbname="postgresql://<login>:<encoded-password>@<new-fqdn>:5432/stratum?sslmode=require" \
     stratum-before-private.dump
   ```

   Verify the restored row counts match the freeze counts, then run the migrate
   Job and verify the `VECTOR` extension and that `document_chunks` has
   embeddings. Before you deploy the chart, compare the queue with the freeze
   record: `active`, `deadLetter` and `scheduled` must match the recorded counts
   unless messages reached the 30-day queue TTL. If `active` is lower, stop
   and reconcile the missing messages before you open writes.
6. Update `database.url` to the new `postgres_fqdn` output, deploy the chart
   and run the section 10 smoke checks. Verify `az lock list` shows
   `CanNotDelete` on the application resource group again. On the new cluster
   KEDA is not paused; it scales the worker for queued messages and the relay
   publishes the restored outbox rows. Resume writes after the smoke checks
   pass, then retire the dump copies with approval.

Record the backup verification, the cutover window, the lock timeline, the new
plan approval and the post-restore row counts in ticket 34.

Stop here for approval. Send the plan summary, the provider version and the
open decisions to the release owner. Do not apply an unapproved plan.

## 5. Apply the infrastructure

```bash
terraform apply /tmp/stratum.tfplan
terraform output -json > /tmp/stratum-tf-outputs.json
```

Read the outputs into variables:

```bash
export RESOURCE_GROUP="$(terraform output -raw resource_group)"
export CLUSTER="$(terraform output -raw cluster_name)"
export ACR="$(terraform output -raw acr_login_server)"
export SB_NAMESPACE="$(terraform output -raw servicebus_namespace)"
export STORAGE_ACCOUNT="$(terraform output -raw storage_account)"
export PG_FQDN="$(terraform output -raw postgres_fqdn)"
export API_CLIENT_ID="$(terraform output -raw api_identity_client_id)"
export WORKER_CLIENT_ID="$(terraform output -raw worker_identity_client_id)"
export KEDA_CLIENT_ID="$(terraform output -raw keda_identity_client_id)"
export AGC_ID="$(terraform output -raw agc_id)"
export AGC_FRONTEND_NAME="$(terraform output -raw agc_frontend_name)"
export AGC_FRONTEND_FQDN="$(terraform output -raw agc_frontend_fqdn)"
export AGC_SUBNET_PREFIX="$(terraform output -raw agc_subnet_prefix)"
export WAF_POLICY_ID="$(terraform output -raw waf_policy_id)"
export ALB_CLIENT_ID="$(terraform output -raw alb_controller_identity_client_id)"
export POSTGRES_PRIVATE_DNS_ZONE="$(terraform output -raw postgres_private_dns_zone)"
```

Record the outputs without secrets:

```bash
printf 'rg=%s\ncluster=%s\nacr=%s\nsb=%s\nstorage=%s\npg=%s\nagc=%s\nagc_frontend=%s\nwaf=%s\npostgres_dns=%s\n' \
  "$RESOURCE_GROUP" "$CLUSTER" "$ACR" "$SB_NAMESPACE" "$STORAGE_ACCOUNT" "$PG_FQDN" \
  "$AGC_ID" "$AGC_FRONTEND_FQDN" "$WAF_POLICY_ID" "$POSTGRES_PRIVATE_DNS_ZONE"
```

Checks:

```bash
az aks show -g "$RESOURCE_GROUP" -n "$CLUSTER" \
  --query "{state:provisioningState,oidc:oidcIssuerProfile.enabled,workloadIdentity:securityProfile.workloadIdentity.enabled}" \
  -o table

az servicebus queue show -g "$RESOURCE_GROUP" --namespace-name "$SB_NAMESPACE" \
  --name documents \
  --query "{maxDeliveryCount:maxDeliveryCount,lockDuration:lockDuration,deadLettering:deadLetteringOnMessageExpiration,ttl:defaultMessageTimeToLive}" \
  -o table

az postgres flexible-server parameter show -g "$RESOURCE_GROUP" -s "pg-${BASE}" \
  --name azure.extensions --query value -o tsv

az role assignment list \
  --scope "$(az servicebus queue show -g "$RESOURCE_GROUP" --namespace-name "$SB_NAMESPACE" --name documents --query id -o tsv)" \
  --query "[].{role:roleDefinitionName,principal:principalId}" -o table

az postgres flexible-server show -g "$RESOURCE_GROUP" -n "pg-${BASE}" \
  --query "{publicNetworkAccess:network.publicNetworkAccess,delegatedSubnet:network.delegatedSubnetResourceId,privateDnsZone:network.privateDnsZoneArmResourceId,sku:sku.name,zone:availabilityZone,ha:highAvailability,backups:backup.backupRetentionDays}" \
  -o json
az postgres flexible-server firewall-rule list -g "$RESOURCE_GROUP" -s "pg-${BASE}" -o table
az storage account show -n "$STORAGE_ACCOUNT" -g "$RESOURCE_GROUP" \
  --query "{publicNetworkAccess:publicNetworkAccess,allowSharedKeyAccess:allowSharedKeyAccess,nestedPublicItems:allowNestedItemsToBePublic}" -o json
az network private-endpoint list -g "$RESOURCE_GROUP" \
  --query "[].{name:name,state:privateLinkServiceConnections[0].privateLinkServiceConnectionState.status,group:privateLinkServiceConnections[0].groupIds[0]}" -o table
az resource show --ids "$WAF_POLICY_ID" \
  --query "{settings:properties.policySettings,managedRules:properties.managedRules.managedRuleSets[].{type:ruleSetType,version:ruleSetVersion}}" -o json
```

Expected:

- AKS state is `Succeeded`, OIDC and workload identity are `true`.
- Queue values are `3`, `PT5M`, `true` and `P30D`.
- The extension parameter is `VECTOR`.
- The queue has the API Sender, Worker Receiver, Worker Sender and KEDA
  Receiver role assignments.
- PostgreSQL reports `publicNetworkAccess: Disabled`, the PostgreSQL delegated
  subnet, the private DNS zone, `GP_Standard_D2ds_v5`, primary zone `1`, HA
  `ZoneRedundant` with standby zone `2`, 14-day backups and no firewall rules.
- Blob reports `publicNetworkAccess: Disabled`, `allowSharedKeyAccess: false`,
  nested public items disabled, the `documents` container is private, and the
  blob private endpoint is `Approved` in the private-endpoint subnet.
- WAF is `Prevention` with DRS 2.1 only, request body checks enabled, a 128 KB
  request body limit and a 40 MB file upload limit. The AGC frontend FQDN is
  recorded for the DNS CNAME.

Connect kubectl:

Install `kubelogin` and convert the kubeconfig to the Azure CLI login for this
Entra-authenticated cluster:

```bash
az aks install-cli --kubelogin-version v0.2.22
az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$CLUSTER" \
  --overwrite-existing
kubelogin convert-kubeconfig -l azurecli
kubectl config current-context
kubectl get nodes -o wide
```

Expected: two nodes are `Ready`. The context names the new cluster.

If `kubectl` returns `Forbidden`, your user has no Kubernetes data-plane role.
Azure RBAC does not grant one to the cluster creator. Grant
`Azure Kubernetes Service RBAC Cluster Admin` on the cluster, or use the admin
credential for this run:

```bash
az aks get-credentials --resource-group "$RESOURCE_GROUP" --name "$CLUSTER" \
  --admin --overwrite-existing
```

The admin credential bypasses Azure RBAC. Record who used it and why. Do not
leave it as the normal access path.

Return to the repository root before the next step:

```bash
cd "$(git rev-parse --show-toplevel)"
```

## 6. Build and push the images

Build for the AKS node architecture. On an Apple silicon machine, Docker
builds `arm64` by default. AKS nodes run `amd64`.

```bash
az acr login --name "${ACR%%.*}"
# If the push is denied, add AcrPush for your user on the registry:
# az role assignment create --assignee-object-id "$(az ad signed-in-user show --query id -o tsv)" \
#   --assignee-principal-type User --role AcrPush \
#   --scope "$(az acr show -n "$ACR_NAME" --query id -o tsv)"
docker build --platform linux/amd64 \
  -f services/ingest-api/Dockerfile \
  -t "$ACR/stratum/ingest-api:0.1.0" .
docker build --platform linux/amd64 \
  -f services/ai-worker/Dockerfile \
  -t "$ACR/stratum/ai-worker:0.1.0" .
```

If policy requires a scan, run it before the push. No Trivy result is
recorded in the repository.

```bash
trivy image "$ACR/stratum/ingest-api:0.1.0"
trivy image "$ACR/stratum/ai-worker:0.1.0"
```

Push both images:

```bash
docker push "$ACR/stratum/ingest-api:0.1.0"
docker push "$ACR/stratum/ai-worker:0.1.0"
```

Record the digests:

```bash
az acr repository show --name "${ACR%%.*}" \
  --image stratum/ingest-api:0.1.0 --query digest -o tsv
az acr repository show --name "${ACR%%.*}" \
  --image stratum/ai-worker:0.1.0 --query digest -o tsv
```

Checks:

- Both pushes succeed.
- Both tags resolve to a digest.
- The AKS kubelet identity has `AcrPull` on the registry.
- If policy requires a scan, record the Trivy output. No Trivy result exists
  in the repository.

## 7. Install KEDA

KEDA must run in `kube-system`. The Terraform federated credential uses
`system:serviceaccount:kube-system:keda-operator`.

```bash
helm repo add kedacore https://kedacore.github.io/charts
helm repo update
export KEDA_CHART_VERSION=2.21.1

helm upgrade --install keda kedacore/keda \
  --namespace kube-system \
  --version "$KEDA_CHART_VERSION" \
  --set podIdentity.azureWorkload.enabled=true \
  --set podIdentity.azureWorkload.clientId="$KEDA_CLIENT_ID" \
  --set podIdentity.azureWorkload.tenantId="$TENANT_ID"
```

Checks:

```bash
kubectl -n kube-system rollout status deployment/keda-operator --timeout=5m
kubectl -n kube-system get sa keda-operator \
  -o jsonpath='{.metadata.annotations.azure\.workload\.identity/client-id}{" "}{.metadata.annotations.azure\.workload\.identity/tenant-id}{"\n"}'
kubectl -n kube-system get pods -o wide
kubectl -n kube-system get pods -l azure.workload.identity/use=true
```

Expected:

- The operator is Ready.
- The service account annotations are the KEDA client ID and the tenant ID.
- The last command lists the operator pod. That shows the label
  `azure.workload.identity/use: "true"`.

The kind run used KEDA 2.21.1. If the annotation is empty, reinstall with the
three `podIdentity.azureWorkload` flags. A KEDA operator without a federated
token cannot read the Service Bus queue.

### 7.1 Install the observability stack

Install the chart in the `observability` namespace before the app chart. Its
collector Service is `otel-collector.observability.svc.cluster.local:4317`,
matching `values-aks.yaml`.

```bash
helm upgrade --install stratum-observability infra/observability \
  --namespace observability \
  --create-namespace \
  --set apps.namespace="$NAMESPACE" \
  --set apps.releaseName="$RELEASE_NAME" \
  --atomic \
  --timeout 10m

kubectl -n observability rollout status deployment/otel-collector --timeout=5m
kubectl -n observability rollout status deployment/jaeger --timeout=5m
kubectl -n observability rollout status deployment/prometheus --timeout=5m
kubectl -n observability rollout status deployment/alertmanager --timeout=5m
kubectl -n observability rollout status deployment/grafana --timeout=5m
```

Checks:

```bash
kubectl -n observability get pods,svc
```

Expected:

- `otel-collector`, `jaeger`, `prometheus`, `alertmanager` and `grafana` are
  Ready.
- The `otel-collector` Service exposes port 4317.
- The Prometheus ConfigMap contains all seven rules from
  `infra/observability/alerts.yaml`, the headless `*-metrics` Service targets,
  the cert-manager target on port 9402 and the Alertmanager target. The
  headless Services publish not-ready Pod addresses, so Prometheus scrapes
  every app Pod, not one Service address, even when a Pod is unhealthy.
- The observability NetworkPolicies allow the app namespace to send OTLP only
  to the collector, allow Prometheus to scrape only the app Pods, cert-manager
  and reach the collector and Alertmanager, allow Grafana to reach only
  Prometheus and Jaeger, and allow no Pod ingress to Grafana. Alertmanager can
  reach public HTTPS on TCP 443 only when the webhook receiver is configured.
- The workflow target check polls for up to 60 seconds, with a 5-second timeout
  per request. It requires healthy API and relay target counts to match their
  Deployment replicas; the worker may be absent.
- `promtool check config` and `promtool check rules` pass inside the
  Prometheus Pod:
  ```bash
  kubectl -n observability exec deployment/prometheus -- \
    /bin/promtool check config /etc/prometheus/prometheus.yml
  kubectl -n observability exec deployment/prometheus -- \
    /bin/promtool check rules /etc/prometheus/alerts.yaml
  ```

Grafana generates an admin password in the `grafana-admin` Secret on the first
install. Read it without printing it into shell history:

```bash
kubectl -n observability get secret grafana-admin \
  -o jsonpath='{.data.admin-password}' | base64 -d; echo
```

Port-forward Prometheus, Alertmanager, Grafana and Jaeger when you need them.
The observability NetworkPolicies block Pod-to-Pod access from other
namespaces, but traffic from the node is still allowed for port-forward:

```bash
kubectl -n observability port-forward svc/prometheus 9090:9090
kubectl -n observability port-forward svc/alertmanager 9093:9093
kubectl -n observability port-forward svc/grafana 3000:3000
kubectl -n observability port-forward svc/jaeger 16686:16686
```

The chart loads seven Prometheus alert rules: four SLO rules plus
`Ingest5xxResponsesHigh`, `AuthOverloadedHigh` and
`PublicCertificateExpirySoon`. Prometheus also scrapes cert-manager on
`cert-manager.cert-manager.svc.cluster.local:9402` through the allowed
`cert-manager` namespace egress on TCP 9402.

Alertmanager uses a no-op `default` receiver with no external notification
integration. To enable the optional HTTPS webhook receiver, pass
`alertmanager.webhook.url` from a mode-0600 values file, for example:

```bash
umask 077
printf 'alertmanager:\n  webhook:\n    url: "https://alerts.example.invalid/stratum"\n' \
  > /tmp/stratum-alertmanager-values.yaml
helm upgrade stratum-observability infra/observability \
  --namespace observability \
  --reuse-values \
  --values /tmp/stratum-alertmanager-values.yaml \
  --wait --timeout 10m
rm -f /tmp/stratum-alertmanager-values.yaml
```

The URL must be `https://` with no spaces. The chart routes alerts to the
`webhook` receiver, enables `send_resolved: true`, and allows Alertmanager TCP
443 egress to public addresses only, excluding RFC 1918 and link-local ranges.
The URL is stored in the `alertmanager-config` Kubernetes Secret and the Helm
release Secret; restrict access and delete the values file after use. The workflow uses
the optional `ALERT_WEBHOOK_URL` environment secret for the same setting.

Optional edge diagnostics are off by default. When
`enable_edge_diagnostics = true`, Terraform creates a `PerGB2018` Log Analytics
workspace (`log-<base>`) and one AGC diagnostic setting that enables
`TrafficControllerAccessLog` and `TrafficControllerFirewallLog`. WAF logs come
from the AGC traffic controller; do not target the WAF policy resource with a
diagnostic setting. Read the workspace ID with
`terraform output -raw edge_diagnostics_workspace_id` and query
`AGCAccessLogs` and `AGCFirewallLogs` in the portal or with `az monitor
log-analytics query`. Live ingestion has not been verified against Azure.

### 7.2 Install the AGC ALB Controller and cert-manager

Install these before the app chart. The ALB Controller installs the Gateway API
CRDs needed by cert-manager and the chart's ingress resources.

```bash
helm upgrade --install alb-controller \
  oci://mcr.microsoft.com/application-lb/charts/alb-controller \
  --namespace azure-alb-system \
  --create-namespace \
  --version 1.13.1 \
  --set albController.namespace=azure-alb-system \
  --set albController.podIdentity.clientID="$ALB_CLIENT_ID" \
  --set albController.installGatewayApiCRDs=true \
  --set albController.securityPolicyFeatureFlag=true \
  --wait --timeout 10m
kubectl -n azure-alb-system rollout status deployment/alb-controller --timeout=5m
kubectl get gatewayclass azure-alb-external -o yaml

helm upgrade --install cert-manager \
  oci://quay.io/jetstack/charts/cert-manager \
  --namespace cert-manager \
  --create-namespace \
  --version v1.19.3 \
  --set config.enableGatewayAPI=true \
  --set crds.enabled=true \
  --wait --timeout 10m
kubectl -n cert-manager rollout status deployment/cert-manager --timeout=5m
kubectl -n cert-manager rollout status deployment/cert-manager-cainjector --timeout=5m
kubectl -n cert-manager rollout status deployment/cert-manager-webhook --timeout=5m
```

Checks:

- `GatewayClass azure-alb-external` shows `Accepted=True`.
- All three cert-manager deployments are Ready.
- The `alb-controller` pod has workload identity annotations for
  `$ALB_CLIENT_ID`; no client secret is present.
- The cert-manager metrics Service is `cert-manager` in namespace
  `cert-manager` on port 9402. Prometheus scrapes it for
  `certmanager_certificate_expiration_timestamp_seconds`; the
  `PublicCertificateExpirySoon` alert warns when the API certificate has less
  than 14 days left.

## 8. Prepare and render the chart values

```bash
umask 077
cp infra/helm/stratum/values-aks.yaml /tmp/stratum-aks.yaml
chmod 600 /tmp/stratum-aks.yaml
${EDITOR:-vi} /tmp/stratum-aks.yaml
```

Fill every value from section 2.2. The file holds secrets, so keep it outside
the repository and delete it after the run.

Check for placeholders. This must print nothing:

```bash
grep -nE '00000000-0000-0000-0000-000000000000|stratum\.azurecr\.io|stratum-sb|stratumsa|url: ""|api\.example\.com|ops@example\.com|alb-example|frontend-example|waf-example' \
  /tmp/stratum-aks.yaml
```

Check the API keys without printing their values:

```bash
awk '
/^[a-z]+:/ { section=$1; sub(":", "", section) }
/^  apiKey: ""/ { print "empty apiKey in " section " (line " NR ")" }
/^  provider: fake/ { print "fake provider in " section " (line " NR ")" }
' /tmp/stratum-aks.yaml
```

Expected: no empty `apiKey` in `seed`. An empty `embedding.apiKey` or
`llm.apiKey` is allowed only when that same section prints `fake provider`.

Check that the database URL is present without printing it:

```bash
test "$(grep -c 'url: "postgres://' /tmp/stratum-aks.yaml)" -eq 1
```

Lint and render:

```bash
helm lint infra/helm/stratum -f /tmp/stratum-aks.yaml
helm template stratum infra/helm/stratum --namespace stratum \
  -f /tmp/stratum-aks.yaml > /tmp/stratum-rendered.yaml
```

Check the rendered output:

- Service account names are `stratum-stratum-api` and
  `stratum-stratum-worker`.
- The migrate Job has `DATABASE_URL` and `runAsUser: 65532`; the worker and
  sweeper have `runAsUser: 10001`.
- The worker Deployment has `replicas: 0` and the ScaledObject has
  `minReplicaCount: 0`.
- Image names use the ACR login server and tag `0.1.0`.
- The ScaledObject has `type: azure-servicebus`, queue `documents` and a short
  Service Bus namespace.
- The TriggerAuthentication `identityId` is the KEDA client ID.
- The three workload identity client IDs are the real IDs, not zeros.
- `seed.enabled` is `true`.
- The Secret has non-empty `DATABASE_URL`, `EMBEDDING_API_KEY` and
  `LLM_API_KEY` when the providers are `openai`.
- `ingress.enabled` is `true`, `ingress.hostname` is `API_HOSTNAME`,
  `ingress.tls.acmeEmail` is `ACME_EMAIL`, and `networkPolicy.apiIngressCidrs`
  contains the AGC subnet prefix.
- The rendered Gateway is `stratum-stratum-api` with class
  `azure-alb-external`, ALB ID annotation `$AGC_ID`, frontend
  `$AGC_FRONTEND_NAME`, listeners `http` on 80 and `https` on 443, and
  certificate Secret `stratum-stratum-api-tls`.
- The HTTPS HTTPRoute points to `stratum-stratum-api:8080`; the HTTP HTTPRoute
  redirects with `301` to HTTPS on port 443; the Issuer solver references the
  Gateway `http` listener; the Certificate names `$API_HOSTNAME`; the
  WebApplicationFirewallPolicy targets the Gateway with `$WAF_POLICY_ID`.
- The API NetworkPolicy allows port 8080 only from the AGC subnet prefix and
  port 9090 from `observability`. The observability stack still has no
  Ingress; smoke uses the port-forward.

Do not share `/tmp/stratum-rendered.yaml`. It contains the Secret values in
plain text.

## 9. Install the chart

```bash
helm upgrade --install stratum infra/helm/stratum \
  --namespace stratum \
  --create-namespace \
  -f /tmp/stratum-aks.yaml \
  --atomic \
  --timeout 10m
```

The pre-install hook runs `/migrate up`. The post-install hook seeds the
tenant when `seed.enabled` is true. `--atomic` removes a failed first install
and rolls back a failed upgrade.

Checks:

```bash
kubectl -n stratum get pods -o wide
kubectl -n stratum get jobs
kubectl -n stratum rollout status deployment/stratum-stratum-api --timeout=5m
kubectl -n stratum rollout status deployment/stratum-stratum-relay --timeout=5m
kubectl -n stratum get scaledobject stratum-stratum-worker
kubectl -n stratum get pdb
kubectl -n stratum get gateway,httproute,issuer,certificate,webapplicationfirewallpolicy
```

Expected:

- The migrate Job has `succeeded=1`.
- The seed Job has `succeeded=1`.
- Both API pods are Ready.
- The relay pod is Ready. It has a relay container and a sweeper container.
- The worker Deployment has 0 replicas. KEDA owns it.
- The ScaledObject is `Ready=True` and `Active=False` while the queue is empty.
- The API PDB shows `ALLOWED DISRUPTIONS` of at least 1.
- Gateway and HTTPRoutes are Accepted. The Issuer is Ready. The Certificate
  becomes Ready after the DNS CNAME exists. The WAF policy targets the
  Gateway.

The seed Job spec and log contain `seed.apiKey`. Delete the Job after every
deployment, including upgrades, so the key is not left in the namespace:

```bash
kubectl -n stratum delete job stratum-stratum-seed
```

Helm also stores the key in its release Secret. Limit access to that Secret.
Key rotation is still parked.

Check the Secret keys without printing values:

```bash
kubectl -n stratum get secret stratum-stratum-env \
  -o go-template='{{range $k, $v := .data}}{{$k}} {{len $v}}{{"\n"}}{{end}}'
```

Expected: when the providers are `openai`, `DATABASE_URL` and the two provider
keys are non-empty. With `fake`, the two provider keys can be empty.
`STORAGE_CONNECTION_STRING` is empty and there is no
`SERVICEBUS_CONNECTION_STRING` key. No storage or Service Bus key is in the
pod.

Check that the workload identity webhook injected the API identity:

```bash
kubectl -n stratum get pods -l app.kubernetes.io/component=api \
  -o jsonpath='{.items[0].spec.containers[0].env[?(@.name=="AZURE_CLIENT_ID")].value}{"\n"}'
```

The output must be the API client ID. If it is empty, the pod label
`azure.workload.identity/use` is missing. Check the Deployment template.

Create the DNS CNAME at your DNS provider from `API_HOSTNAME` to
`$AGC_FRONTEND_FQDN`, wait for propagation, then wait for the Certificate:

```bash
dig +short CNAME "$API_HOSTNAME"
kubectl -n stratum get challenges
kubectl -n stratum describe certificate stratum-stratum-api-tls
kubectl -n stratum get certificate stratum-stratum-api-tls \
  -o jsonpath='{range .status.conditions[*]}{.type}={.status} {end}'; echo
```

Certificate `Ready` becomes `True` only after the HTTP-01 challenge succeeds.
Then check HTTPS and the redirect:

```bash
curl -fsS --max-time 10 "https://$API_HOSTNAME/healthz"
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' --max-time 10 \
  "http://$API_HOSTNAME/healthz"
# Expected: 301 https://$API_HOSTNAME/healthz
```

## 10. Verify live

The port-forward below drives the smoke checks. Section 10.5 verifies the
public AGC HTTPS listener and private data access.

Open a second terminal for the port-forward. Keep it open during the test.

```bash
kubectl -n stratum port-forward svc/stratum-stratum-api 8080:8080
```

In the first terminal:

```bash
export API="http://127.0.0.1:8080"
export API_KEY="$SEED_API_KEY"
# If the shell changed, set API_KEY to the seed key from section 2.2.
```

### 10.1 Upload, index and search

```bash
REF="aks-smoke-$(date +%s)"
printf 'Stratum AKS smoke test. Reference code %s.\n' "$REF" > /tmp/stratum-smoke.txt

RESP="$(curl -fsS -X POST "$API/v1/documents" \
  -H "X-API-Key: $API_KEY" \
  -H "Idempotency-Key: $REF" \
  -F 'file=@/tmp/stratum-smoke.txt;type=text/plain')"
DOC="$(printf '%s' "$RESP" | python3 -c 'import json,sys; print(json.load(sys.stdin)["document_id"])')"
printf 'document_id=%s\n' "$DOC"
```

Wait for `INDEXED`:

```bash
STATUS=""
for _ in $(seq 1 60); do
  STATUS="$(curl -fsS "$API/v1/documents/$DOC" -H "X-API-Key: $API_KEY" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
  [ "$STATUS" = "INDEXED" ] && break
  [ "$STATUS" = "FAILED" ] && break
  sleep 2
done
printf 'status=%s\n' "$STATUS"
test "$STATUS" = "INDEXED"
```

Search:

```bash
curl -fsS -X POST "$API/v1/search" \
  -H "X-API-Key: $API_KEY" \
  -H 'Content-Type: application/json' \
  -d "{\"query\":\"$REF\",\"limit\":5}" \
  | DOC="$DOC" python3 -c '
import json, os, sys
data = json.load(sys.stdin)
assert any(r["document_id"] == os.environ["DOC"] for r in data["results"])
print("search found the document")
'
```

Replay the same key with the same bytes. It must return `200`, the same ID and
`replayed=true`. Send the same key with different bytes. It must return `422`.

### 10.2 Failure path and Service Bus dead letter

```bash
printf 'this is not a pdf\n' > /tmp/stratum-bad.pdf
BAD="$(curl -fsS -X POST "$API/v1/documents" \
  -H "X-API-Key: $API_KEY" \
  -H "Idempotency-Key: aks-bad-$(date +%s)" \
  -F 'file=@/tmp/stratum-bad.pdf;type=application/pdf')"
BAD_ID="$(printf '%s' "$BAD" | python3 -c 'import json,sys; print(json.load(sys.stdin)["document_id"])')"
```

Wait for `FAILED`:

```bash
for _ in $(seq 1 60); do
  BAD_STATUS="$(curl -fsS "$API/v1/documents/$BAD_ID" -H "X-API-Key: $API_KEY" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
  [ "$BAD_STATUS" = "FAILED" ] && break
  sleep 2
done
curl -fsS "$API/v1/documents/$BAD_ID" -H "X-API-Key: $API_KEY"
```

The status must be `FAILED` and the error code must be `pdf_parse_failed`.
Then check the dead letter count:

```bash
az servicebus queue show -g "$RESOURCE_GROUP" --namespace-name "$SB_NAMESPACE" \
  --name documents --query "countDetails.deadLetterMessageCount" -o tsv
```

Expected: `deadLetterMessageCount` is at least 1 after the worker finishes.
The count can lag a few seconds. If the document is `FAILED` and the count is
zero, read the worker logs:

```bash
kubectl -n stratum logs -l app.kubernetes.io/component=worker --tail=100
```

A malformed PDF must not retry. The worker dead-letters the message with the
error code as the reason. It does not abandon it.

Do not purge the dead letter queue. Inspect and replay it with `stratum-dlq`
from a one-shot Pod that uses the worker service account (it has the Service
Bus receiver role and workload identity) and the chart environment secret.
Apply a Job like this with the worker image and namespace:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-dlq
  namespace: stratum
spec:
  backoffLimit: 0
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      serviceAccountName: stratum-stratum-worker
      restartPolicy: Never
      securityContext:
        runAsNonRoot: true
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: dlq
          image: REPLACE_WITH_ACR/stratum/ai-worker:0.1.0
          command: ["stratum-dlq", "list", "--limit", "100"]
          envFrom:
            - secretRef:
                name: stratum-stratum-env
          env:
            - name: BROKER_BACKEND
              value: servicebus
            - name: SERVICEBUS_FQDN
              value: "<namespace>.servicebus.windows.net"
            - name: SERVICEBUS_QUEUE
              value: documents
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
            runAsUser: 10001
            runAsGroup: 10001
```

Run the Job and read its log:

```bash
kubectl apply -f /tmp/stratum-dlq.yaml
kubectl -n stratum wait --for=condition=complete job/stratum-dlq --timeout=2m
kubectl -n stratum logs job/stratum-dlq
kubectl -n stratum delete job stratum-dlq
```

`list` peeks without locking or removing messages and shows the sequence,
document ID, error reason, attempt and time. For the next page, add
`--after <sequence>`. To replay after the fix is live, change the command to
`["stratum-dlq", "replay", "--all"]` or
`["stratum-dlq", "replay", "--document", "<document_id>"]`; add `--dry-run`
first to see what would be attempted. Non-dry-run replay starts at the head and
does not accept `--after`. It completes only messages whose `FAILED` document
was requeued; skipped, invalid and failed messages stay in the dead-letter
queue. The portal and Service Bus Explorer remain read-only fallback views.

### 10.3 Worker scaling

KEDA scales the worker from 0. Fill the queue with enough work to cross the
queue length of 5. Upload 12 small text files, or run the k6 spike against
the port-forward:

```bash
BASE_URL="$API" API_KEY="$API_KEY" k6 run loadtests/ingest_spike.js
```

The k6 run uses real embedding and LLM calls when the providers are `openai`.
Set a cost cap or use `fake` for this test.

Watch the worker in one terminal:

```bash
kubectl -n stratum get deployment stratum-stratum-worker -w
```

In a second terminal, watch the worker pods:

```bash
kubectl -n stratum get pods -l app.kubernetes.io/component=worker -w
```

Expected: the worker scales above 0 while messages wait, then back to 0 after
the queue drains. Allow up to about 6 minutes: the HPA keeps a 300 second
scale-down stabilization window, then KEDA waits its 60 second cooldown before
scale to zero. The kind run with `minReplicas: 1` took about 5 minutes to scale
in. If it stays at 0 with messages, check:

```bash
kubectl -n stratum describe scaledobject stratum-stratum-worker
kubectl -n stratum describe triggerauthentication stratum-stratum-keda-auth
kubectl -n kube-system logs deployment/keda-operator --tail=100
```

The usual cause is a missing service account annotation on `keda-operator` or
a missing role assignment on the queue.

### 10.4 Record evidence

Record these items in
[ticket 34](../../.scratch/stratum/issues/34-aks-deployment.md). Ticket 25 is
the kind/KEDA run and is not the AKS record.

- Workflow run URL and environment approval, or the manual run start time.
- Code commit, chart version, KEDA chart version, Terraform and provider
  versions.
- Plan summary and apply time.
- Terraform plan resource types, the static-secret resource check, the
  sensitive `administrator_password` line and the apply result (ticket 27).
- Resource names and outputs. Do not record secrets.
- AGC frontend FQDN, AGC ID, WAF policy ID, ALB controller identity client ID,
  ALB Controller and cert-manager versions, DNS CNAME, Certificate Ready
  status, HTTPS and redirect results, WAF block result and API NetworkPolicy
  AGC CIDR.
- Private data evidence: PostgreSQL public access disabled, delegated subnet,
  private DNS zone, SKU/zones/HA/backup settings and empty firewall rules;
  Blob public access and shared-key access disabled, private container,
  private endpoint and private DNS resolution.
- Terraform safety guardrails: `budget_name` output, monthly amount, alert
  email, `resource_group_lock` output, the state resource group
  `CanNotDelete` lock, state blob versioning and 30-day delete retention, and
  confirmation that `prevent_destroy` blocks a destroy plan for the data
  services.
- Both image tags and digests. The workflow uses the commit SHA; the manual
  path uses `0.1.0`.
- Queue settings and role assignments.
- API, relay and migrate Job state.
- `make check` result, the live Service Bus results and the no-connection-string
  checks (ticket 28).
- The smoke result and the search result.
- The `Check rollback path` summary (or manual `helm history` output) and the
  post-deploy smoke result, including the resolved rollback revision or
  `uninstall` for a first install.
- The dead letter count for the malformed PDF.
- The worker scale-out maximum and the idle count after the drain.
- The observability release history, Pod state and collector Service.
- Prometheus targets (`ingest-api`, `outbox-relay`, `ai-worker`,
  `otel-collector`, `cert-manager`), the seven loaded alert rules (four SLO
  plus 5xx, auth overload and certificate expiry), the Alertmanager target and
  receiver mode, the Grafana `Stratum pipeline` dashboard and one trace in
  Jaeger.
- When edge diagnostics are enabled, the `edge_diagnostics_workspace_id` and
  `edge_diagnostics_workspace_name` outputs and one Log Analytics query result
  from `AGCAccessLogs` or `AGCFirewallLogs`; when disabled, record that no
  diagnostic workspace was created.
- Every item from section 1 that the run did not cover.

### 10.5 Edge, WAF and private-data checks

Run these checks against the public hostname after Certificate Ready:

```bash
curl -fsS --max-time 10 "https://$API_HOSTNAME/healthz"
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' --max-time 10 \
  "http://$API_HOSTNAME/healthz"
curl -sS -o /dev/null -w '%{http_code}\n' --max-time 10 \
  "https://$API_HOSTNAME/healthz?id=1%20or%201=1"
```

Expected: `/healthz` succeeds over HTTPS, the HTTP request returns `301` with an
HTTPS location, and the SQL-injection test request returns `403` from the WAF
in Prevention mode. The public HTTPS HTTPRoute exposes only `/v1` paths and
Exact `/healthz`; `/readyz` stays internal for Kubernetes probes and the
port-forward. AGC has no WAF rate-limit rule. Edge diagnostics are opt-in:
leave `enable_edge_diagnostics` false to keep using the curl outputs and WAF
policy settings as evidence, or set it to true before apply to create the Log
Analytics workspace and the AGC diagnostic setting for
`TrafficControllerAccessLog` and `TrafficControllerFirewallLog`. WAF logs come
from the AGC traffic controller, identified by the WAF policy ID; Microsoft
publishes no diagnostic log categories for the WAF policy resource itself.
When enabled, verify the outputs and query logs (confirm the table names in
the workspace; resource-specific destination tables are expected):

```bash
terraform -chdir=infra/terraform/azure output -raw edge_diagnostics_workspace_id
az monitor log-analytics query \
  --workspace "$(terraform -chdir=infra/terraform/azure output -raw edge_diagnostics_workspace_id)" \
  --analytics-query "AGCFirewallLogs | take 10" -o table
az monitor log-analytics query \
  --workspace "$(terraform -chdir=infra/terraform/azure output -raw edge_diagnostics_workspace_id)" \
  --analytics-query "AGCAccessLogs | take 10" -o table
```

If `waf_allowed_ip_cidrs` is non-empty, a request from a client outside the
list also returns `403`, except on the exempt
`/.well-known/acme-challenge/` path. Check the three public edge alerts
(`Ingest5xxResponsesHigh`, `AuthOverloadedHigh` and
`PublicCertificateExpirySoon`) are loaded in Prometheus and appear in
Alertmanager; to prove certificate expiry alerting, inspect the cert-manager
target metric `certmanager_certificate_expiration_timestamp_seconds` rather
than waiting for expiry.

Check the ingress objects and API NetworkPolicy:

```bash
kubectl -n stratum get gateway stratum-stratum-api -o yaml
kubectl -n stratum get httproute
kubectl -n stratum get issuer,certificate
kubectl -n stratum get webapplicationfirewallpolicy -o yaml
kubectl -n stratum get networkpolicy stratum-stratum-api -o yaml
```

Check private DNS resolution from a temporary Pod in the app namespace:

```bash
kubectl -n stratum run dns-check --rm -i --restart=Never \
  --image=busybox:1.36 -- sh -c \
  "nslookup pg-${BASE}.postgres.database.azure.com; nslookup ${STORAGE_ACCOUNT}.blob.core.windows.net"
```

Both names must resolve to private addresses from the VNet; record the output
without any secret. The upload checks in section 10 can still use the
port-forward if the certificate is not yet Ready, but a public-endpoint check
requires `Ready=True` and the DNS CNAME.

## 11. Rollback

Choose the smallest rollback that restores service. Do not destroy resources
to fix an application error.

| Trigger | Action | Data effect |
|---|---|---|
| Values are wrong and the first install fails | `--atomic` already removed the release. Fix the values and install again | Database rows from the failed hook may remain |
| Values are wrong during an upgrade | `--atomic` already rolled back to the previous revision before smoke. Inspect committed migrations and schema compatibility before retrying | Database rows from the failed hook may remain |
| The post-deploy smoke fails | The workflow verifies deployment-marker and revision ownership, never auto-rolls back an existing release, uninstalls only a first install or non-live release that deployed the expected baseline revision, and fails. Check schema compatibility and use 11.1 | Smoke documents remain |
| The new application revision is bad | Roll back the Helm release | None |
| The observability revision is bad | `helm rollback stratum-observability <revision> -n observability` | Metrics and traces reset |
| One image tag is bad | Install the previous tags | None |
| API TLS ingress or WAF config is wrong | Fix the values and `helm upgrade`, or roll back the Helm release; inspect `Gateway`, `HTTPRoute`, `Issuer`, `Certificate` and `WebApplicationFirewallPolicy` in `stratum`. Fix DNS separately | None |
| The queue backs up or the worker loops | Pause KEDA, stop the API, fix the worker | Messages stay; dead letters expire after 30 days |
| A migration must be undone | Run `/migrate -down` in a one-off Job | Drops all tables and rows |
| The whole environment must go | Uninstall the chart, remove the guardrails in a reviewed change, then `terraform destroy` | Deletes the database, blobs, queue and images |

### 11.1 Roll back the application

Before deploying, the workflow records whether the application release was
live and its rollback baseline, or `uninstall` when no release was live. It
classifies the release from `helm list --all` as live, present or absent, and
records the highest retained Helm revision separately. The expected deployed
revision is the live baseline plus one, or the highest retained revision plus
one for a present non-live release; only a verified absent release uses
revision 0 and expected revision 1. An unreadable retained history for a
present non-live release fails the baseline. It gives the Helm release a
unique deployment marker for
that run. Freeze all deploys, rollbacks, uninstalls and manual release changes
from before baseline capture until smoke and recovery finish; the shared
`deploy-aks` concurrency group does not serialize manual Helm commands. If
post-deploy smoke fails, it verifies that the current Helm revision and
deployment marker still belong to this run and re-checks ownership immediately
before uninstall; Helm has no compare-and-set operation and the check is not
atomic with uninstall. The smoke-failure recovery step never runs automatic
Helm rollback of an existing release: a failed earlier Helm upgrade can commit
migrations before atomic rollback, so a later no-op migrate hook does not
prove the baseline schema is compatible. The deploy step's `--atomic` flag can
still roll back a failed upgrade before smoke runs; committed migrations remain,
so inspect schema compatibility before retrying. Recovery uninstalls only a
first install or non-live release that deployed the expected baseline revision
after confirming ownership, then fails the job. Smoke failure does not
guarantee that the previous release was restored; inspect the recovery step
and history. After smoke passes, `Check rollback path` validates both histories
with the recorded live-before state, compares the application target to the
pre-deploy baseline, verifies the previous manifests, and writes the summary.
For the manual path, inspect the history first:

```bash
helm history stratum -n stratum
# Set REVISION to the release you will restore.
REVISION=1
helm rollback stratum "$REVISION" -n stratum --wait --timeout 10m
```

A first install has no previous revision. Use uninstall instead:

```bash
helm uninstall stratum -n stratum
```

Uninstall removes the release objects. It keeps the database, the blobs, the
Service Bus queue and the ACR images. Completed hook Jobs can remain; delete
them by hand if needed.

A Helm rollback does not run the migration job. The migration hook is
annotated `pre-install,pre-upgrade` only. The schema stays at the newer
version. Roll back the application only when the old code works with that
schema. The workflow narrows the ownership race by re-checking the Helm
revision immediately before uninstall, but Helm has no compare-and-set
operation. Keep the release freeze from before baseline capture through
recovery, and coordinate with other operators through the shared `deploy-aks`
workflow concurrency group. For emergency access
revocation while keeping the deployment, use the lock and durable Terraform
procedure in
[`github-oidc-deploy.md`](github-oidc-deploy.md#emergency-access-revocation-while-keeping-the-deployment).

### 11.2 Stop intake and pause the worker

Scale the API to zero. This stops new uploads. The relay can still publish
outbox rows that already exist.

```bash
kubectl -n stratum scale deployment/stratum-stratum-api --replicas=0
kubectl -n stratum annotate scaledobject stratum-stratum-worker \
  autoscaling.keda.sh/paused=true --overwrite
```

The annotation stops KEDA from changing the replica count. It does not stop
running pods. To stop the consumers, scale the worker to zero after the
annotation:

```bash
kubectl -n stratum scale deployment/stratum-stratum-worker --replicas=0
```

A worker that stops during a message leaves the Service Bus lock. The lock
expires after 5 minutes. The document lease expires after 10 minutes and the
sweeper returns it to `PENDING`.

Remove the pause annotation to resume:

```bash
kubectl -n stratum annotate scaledobject stratum-stratum-worker \
  autoscaling.keda.sh/paused-
```

Then restore the API:

```bash
kubectl -n stratum scale deployment/stratum-stratum-api --replicas=2
```

### 11.3 Undo the database schema

This is destructive. It drops the tables and all document data. Use it only
on a disposable environment, or restore from a backup first.

Create `/tmp/stratum-migrate-down.yaml`:

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-migrate-down
  namespace: stratum
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      securityContext:
        runAsNonRoot: true
        seccompProfile:
          type: RuntimeDefault
      containers:
        - name: migrate
          image: REPLACE_WITH_ACR/stratum/ingest-api:0.1.0
          command: ["/migrate", "-down"]
          env:
            - name: MIGRATIONS_DIR
              value: /migrations
          envFrom:
            - secretRef:
                name: stratum-stratum-env
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities:
              drop: ["ALL"]
            runAsUser: 65532
            runAsGroup: 65532
```

Replace the image, apply it and read the log:

```bash
kubectl apply -f /tmp/stratum-migrate-down.yaml
kubectl -n stratum wait --for=condition=complete job/stratum-migrate-down --timeout=3m
kubectl -n stratum logs job/stratum-migrate-down
```

Delete the Job after the run:

```bash
kubectl -n stratum delete job stratum-migrate-down
```

The migration binary takes the `-down` flag. A positional `down` would run the
default up path. Each migration file runs in its own transaction. A failed
file does not leave a half-applied file, but earlier files stay applied.
`/migrate -down` reverts every recorded migration, newest first.

### 11.4 Remove the environment

The data services and the application resource group lock have
`prevent_destroy = true`, and the bootstrap puts a `CanNotDelete` lock on the
state resource group. The normal `terraform plan -destroy` path fails until an
operator deliberately removes the guardrails. For a disposable environment,
get release owner approval and back up the data first.

CI runs `scripts/ci/check_deploy_safety.py` on every change and requires these
guardrails. CI has no teardown bypass. Do the removal on a reviewed teardown
branch and update the checker and its tests in the same change so CI passes;
do not merge that branch to `main` if the repository will deploy a protected
environment later. In that reviewed change:

- Remove the `prevent_destroy` blocks from the six data resources and
  `azurerm_management_lock.resource_group`.
- Remove the `azurerm_management_lock.resource_group` resource from
  `infra/terraform/azure/main.tf`.
- Remove the `resource_group_lock` output from
  `infra/terraform/azure/outputs.tf`; it references the deleted resource.
- Update `scripts/ci/check_deploy_safety.py` and its tests for the teardown
  state.

Apply the reviewed change so Azure deletes the lock. Keep the state resource
group lock for audit. If you must remove it after a state backup, set
`TF_STATE_RESOURCE_GROUP` to the state resource group from the bootstrap and
`STATE_LOCK_NAME` (default `stratum-state-protect`), then run
`az lock delete --name "$STATE_LOCK_NAME" --resource-group "$TF_STATE_RESOURCE_GROUP"`
only with approval. Then remove the Helm releases and destroy the Terraform
resources. Read the destroy plan before you apply it.

```bash
helm uninstall stratum -n stratum
helm uninstall stratum-observability -n observability
helm uninstall keda -n kube-system
helm uninstall alb-controller -n azure-alb-system
helm uninstall cert-manager -n cert-manager

cd infra/terraform/azure
export RESOURCE_GROUP="$(terraform output -raw resource_group)"
export TF_STATE_RESOURCE_GROUP="<state resource group from bootstrap>"
export STATE_LOCK_NAME="stratum-state-protect"
read -r -s -p "PostgreSQL admin password: " TF_VAR_postgres_admin_password
export TF_VAR_postgres_admin_password
terraform plan -destroy -var-file=deploy.local.tfvars -out=/tmp/stratum-destroy.tfplan
terraform apply /tmp/stratum-destroy.tfplan
```

The destroy plan removes the resource group, AKS, ACR images, Service Bus
queue, storage account, PostgreSQL server, the VNet, the AGC/WAF edge, private
endpoints and private DNS zones, and all identities. This deletes all data. It
cannot be undone.

After the destroy:

```bash
terraform state list
az group show --name "$RESOURCE_GROUP" --query properties.provisioningState
```

The state list must be empty and the resource group must be gone. If the
group remains, check the destroy log before you retry. Do not delete the
resource group by hand while Terraform state still exists.

### 11.5 Service Bus dead letters

Service Bus dead letters are messages, not Kubernetes objects. A Helm
rollback does not change them.

- List messages with `stratum-dlq list` through the operator Job in section
  10.2. It peeks without locking or removing messages; use `--after <sequence>`
  for the next page.
- Replay only after the worker fix is live. Use `stratum-dlq replay --all
  --dry-run` first, then `replay --all` or `replay --document <id>`.
- Replay completes only messages whose `FAILED` document was requeued. Skipped,
  invalid and failed messages stay in the dead-letter queue for follow-up.
- The Azure portal and Service Bus Explorer remain read-only fallback views.
- Do not purge the queue while you still need the evidence.
- Dead letters expire after 30 days by default. The Terraform sets
  `P30D`.

### 11.6 Emergency access revocation while keeping the deployment

A `CanNotDelete` lock on the application or state resource group can block
deletion of RBAC role assignments at the locked scope. Changing a principal ID
or dropping a Terraform assignment does not revoke the old grant while the
lock remains. For emergency revocation without tearing down the deployment,
follow the lock backup, temporary lock removal, role removal or replacement,
lock restore and verification steps in
[github-oidc-deploy.md](github-oidc-deploy.md#emergency-access-revocation-while-keeping-the-deployment).
Run that procedure's preflight before removing the lock to load the approved
`deploy.local.tfvars` inputs and PostgreSQL password, and pass the reviewed
empty or replacement `deploy_principal_id`. If the compromised principal is
the ALB controller workload identity, also remove its federated credential and
the three `azurerm_role_assignment.alb_*` grants in a reviewed Terraform
change. Do not use the section 11.4 teardown procedure for this. Record the
revocation and lock timeline, rotate affected credentials, and confirm
`az lock list` shows `CanNotDelete` restored.

## 12. Close-out

- [ ] Attach the evidence from section 10.4 to ticket 34.
- [ ] Record the budget alert, application and state resource locks,
      state blob versioning/soft delete, post-deploy smoke result and rollback
      path summary.
- [ ] Confirm the seed Job is deleted and the seed key is not in the
      repository. Limit access to the Helm release Secret.
- [ ] Record the AGC/WAF/TLS evidence, the DNS CNAME and Certificate Ready
      result, HTTPS/redirect/WAF checks, API NetworkPolicy AGC CIDR and the
      PostgreSQL/Blob private-access results in ticket 34.
- [ ] Update ticket 27 with the Terraform plan, the static-secret check and
      the apply result, including the AKS VNet replacement warning for any
      pre-ticket-41 cluster.
- [ ] Update ticket 28 with the live Service Bus result from section 10.
- [ ] Update `docs/mvp.md` and the release checklist only with observed
      evidence.
- [ ] Delete `/tmp/stratum-aks.yaml`, `/tmp/stratum-rendered.yaml`,
      `/tmp/stratum.tfplan`, `/tmp/stratum-destroy.tfplan`,
      `/tmp/stratum-tfplan.txt`, `/tmp/stratum-tf-outputs.json`,
      `/tmp/stratum-smoke.txt`, `/tmp/stratum-bad.pdf` and
      `/tmp/stratum-migrate-down.yaml`.
- [ ] Store any values you still need in the team secret store.
- [ ] Keep the deployment parked until the release owner approves a
      production plan.

## Related documents

- Automated GitHub OIDC path: [`github-oidc-deploy.md`](github-oidc-deploy.md)
- MVP scope and acceptance: [`docs/mvp.md`](../mvp.md)
- Release checklist: [`docs/releases/v0.1.0-checklist.md`](../releases/v0.1.0-checklist.md)
- Workload identity decision: [`docs/adr/0003-workload-identity.md`](../adr/0003-workload-identity.md)
- Autoscaling decision: [`docs/adr/0004-keda-autoscaling.md`](../adr/0004-keda-autoscaling.md)
- Broker port decision: [`docs/adr/0001-broker-port.md`](../adr/0001-broker-port.md)
- Local kind stack: [`infra/kind/README.md`](../../infra/kind/README.md)
- External and private access decision/evidence:
  [ticket 41](../../.scratch/stratum/issues/41-safe-external-private-access.md)
