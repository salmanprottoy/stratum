# Deploy Stratum to AKS with Service Bus

**Status:** Draft, not executed. The automated path is
[`github-oidc-deploy.md`](github-oidc-deploy.md); this manual runbook is the
break-glass path. No AKS cluster, Service Bus namespace or Terraform state
exists for this run. The commands below are a plan.

**Applies to:** chart `0.1.0`, `infra/terraform/azure` and `main` at or after
`8999f1d` (chart `0.1.0` plus the post-release chart fixes). Record the exact
commit you deploy in ticket 34.

**Use this runbook to:** create the Azure resources, push the images, install
KEDA and the chart, verify one document end to end, and roll back.

**Do not use this runbook to:** publish a release, claim production readiness,
or expose a public endpoint. The chart has no Ingress or TLS.

## 1. Current state

The repository has these assets:

- Terraform creates AKS with OIDC and workload identity, ACR, Service Bus,
  Blob, PostgreSQL 17, three user-assigned identities, three federated
  credentials and the role assignments.
- The chart has an API, a relay with a sweeper, a worker, a migration hook, a
  seed hook, a ScaledObject, a PodDisruptionBudget and NetworkPolicies.
  Containers use numeric non-root user IDs.
- CI runs `terraform fmt -check`, `terraform init -backend=false`,
  `terraform validate`, the Terraform secret policy check, `helm lint`, an
  AKS values render and the AKS render checks. `.terraform-version` pins
  Terraform 1.15.8 for CI and version managers that read it.
- Terraform also creates a monthly Azure subscription budget alert, a
  `CanNotDelete` lock on the application resource group, and
  `prevent_destroy` lifecycles for the data services and the lock. The
  bootstrap adds a `CanNotDelete` lock to the state resource group and
  enables blob versioning and 30-day blob delete retention on the state
  account.
- The observability chart in `infra/observability` deploys the OpenTelemetry
  collector, Jaeger, Prometheus with the SLO alert rules, Alertmanager and
  Grafana with the Stratum pipeline dashboard.
- The manual `deploy` workflow in `.github/workflows/deploy.yml` builds and
  pushes both images, applies Terraform with remote state, installs the
  observability stack and KEDA, and deploys the chart. It records the pre-deploy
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
  values. The database URL is empty.
- The workflow can push images, but it has not run. The manual path still
  needs a push.
- Terraform has a partial `azurerm` backend. The state account, OIDC app and
  backend config come from the bootstrap in
  [`github-oidc-deploy.md`](github-oidc-deploy.md). The state contains the
  PostgreSQL admin password.
- The module opens PostgreSQL to Azure services. It does not use a private
  endpoint or a delegated subnet.
- The cluster has two fixed nodes and no cluster autoscaler. KEDA can ask for
  10 workers, but 10 may not fit.
- Terraform does not install KEDA. The deploy workflow installs it; section 7
  is the manual path. Terraform creates the KEDA identity and federated
  credential only.
- The chart puts the database URL and the provider API keys in a Kubernetes
  Secret. It does not use Key Vault or External Secrets.
- The chart has no Ingress. The smoke test uses a port-forward.
- The Service Bus adapter has unit tests and local emulator contract tests only. This run is its first live Azure test.
- `stratum-dlq` supports Kafka only. Read and replay Service Bus dead letters
  in the Azure portal or Service Bus Explorer.
- The Terraform provider lock file is ignored by git, so `terraform init` can
  select a different `4.x` provider. Record the version you use.

### Decisions to make before step 4

| Decision | State in the repo | Choose before the run |
|---|---|---|
| Terraform state | Remote backend (bootstrap) | Use the bootstrap state account and backend config |
| PostgreSQL access | Public, Azure services rule | Accept it for a test, or change to private access |
| Public API | None | Port-forward only, or add Ingress and TLS |
| Observability | `infra/observability` chart; collector URL in `values-aks.yaml` | Install the chart before the app chart (section 7.1) |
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
It does not cover PostgreSQL or the LLM provider.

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
  Microsoft.Consumption Microsoft.Authorization; do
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

Both must print `true`. If one prints `false`, choose a different
`name_prefix` or `environment` before the apply.

Exit criteria:

- All tools meet the minimum version.
- The account and tenant are the intended ones.
- All seven providers are registered.
- Both names are available.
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

- The first apply adds the resource group, AKS, ACR, Service Bus, storage,
  PostgreSQL, three identities, three federated credentials, the role
  assignments, the subscription budget, the application resource group lock
  and the `prevent_destroy` protections. Check for unexpected destroys or
  replacements.
- The plan includes one `azurerm_consumption_budget_subscription` with three
  enabled notifications to the approved `budget_alert_email`, and one
  `azurerm_management_lock` with `lock_level = "CanNotDelete"`. A plan that
  destroys or replaces a data service fails because of `prevent_destroy`.
  Stop, correct or revert the Terraform change, and review a new plan; a Helm
  rollback does not change the Terraform configuration. If replacement is
  intentional, require a separately approved data migration or teardown.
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
- The PostgreSQL firewall rule `0.0.0.0` to `0.0.0.0` is the Azure services
  rule. It is not a private endpoint. Accept it only for a test deployment.
- The AKS node pool is two `Standard_D2s_v5` nodes. It is not autoscaling.
- The provider version in the plan matches the version you intend to record.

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
```

Record the outputs without secrets:

```bash
printf 'rg=%s\ncluster=%s\nacr=%s\nsb=%s\nstorage=%s\npg=%s\n' \
  "$RESOURCE_GROUP" "$CLUSTER" "$ACR" "$SB_NAMESPACE" "$STORAGE_ACCOUNT" "$PG_FQDN"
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
```

Expected:

- AKS state is `Succeeded`, OIDC and workload identity are `true`.
- Queue values are `3`, `PT5M`, `true` and `P30D`.
- The extension parameter is `VECTOR`.
- The queue has the API Sender, Worker Receiver, Worker Sender and KEDA
  Receiver role assignments.
- The Blob container is private.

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
- The Prometheus ConfigMap contains all four rules from
  `infra/observability/alerts.yaml`, the headless `*-metrics` Service targets
  and the Alertmanager target. The headless Services publish not-ready Pod
  addresses, so Prometheus scrapes every app Pod, not one Service address, even
  when a Pod is unhealthy.
- The observability NetworkPolicies allow the app namespace to send OTLP only
  to the collector, allow Prometheus to scrape only the app Pods and reach the
  collector and Alertmanager, allow Grafana to reach only Prometheus and Jaeger,
  and allow no Pod ingress to Grafana.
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

Alertmanager uses a default receiver with no external notification
integration. Add a receiver before you depend on paging.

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
grep -nE '00000000-0000-0000-0000-000000000000|stratum\.azurecr\.io|stratum-sb|stratumsa|url: ""' \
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
- No Ingress object appears. Traffic is port-forward only.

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
```

Expected:

- The migrate Job has `succeeded=1`.
- The seed Job has `succeeded=1`.
- Both API pods are Ready.
- The relay pod is Ready. It has a relay container and a sweeper container.
- The worker Deployment has 0 replicas. KEDA owns it.
- The ScaledObject is `Ready=True` and `Active=False` while the queue is empty.
- The API PDB shows `ALLOWED DISRUPTIONS` of at least 1.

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

## 10. Verify live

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

Do not purge the dead letter queue. Use the portal or Service Bus Explorer to
inspect or resubmit the message. `stratum-dlq` does not support Service Bus.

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
  `otel-collector`), the four loaded SLO alert rules, the Alertmanager target,
  the Grafana `Stratum pipeline` dashboard and one trace in Jaeger.
- Every item from section 1 that the run did not cover.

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
queue, storage account, PostgreSQL server and all identities. This deletes
all data. It cannot be undone.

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

- Inspect the queue in the portal or Service Bus Explorer.
- Resubmit a message only after the worker fix is live.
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
empty or replacement `deploy_principal_id`. Do not use the section 11.4
teardown procedure for this. Record the revocation and lock timeline, rotate
affected credentials, and confirm `az lock list` shows `CanNotDelete` restored.

## 12. Close-out

- [ ] Attach the evidence from section 10.4 to ticket 34.
- [ ] Record the budget alert, application and state resource locks,
      state blob versioning/soft delete, post-deploy smoke result and rollback
      path summary.
- [ ] Confirm the seed Job is deleted and the seed key is not in the
      repository. Limit access to the Helm release Secret.
- [ ] Update ticket 27 with the Terraform plan, the static-secret check and
      the apply result.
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
