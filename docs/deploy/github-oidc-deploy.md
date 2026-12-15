# Deploy Stratum to AKS with GitHub OIDC

**Status:** Implemented, not executed against Azure. The workflow, bootstrap
script and guardrail tests pass locally. No Azure subscription, AKS cluster or
Terraform state was available for a live run. Ticket 34 holds the live evidence.

**Use this document to:** bootstrap remote Terraform state and a GitHub OIDC
identity, configure the `aks` environment, run the deploy workflow, verify the
release and roll back.

**Do not use this document to:** claim production readiness or expose a public
endpoint. The chart has no Ingress or TLS. The manual break-glass path remains
in [`aks-servicebus-runbook.md`](aks-servicebus-runbook.md).

## 1. What the workflow does

[`.github/workflows/deploy.yml`](../../.github/workflows/deploy.yml) is a manual
`workflow_dispatch` workflow. It runs only from `main` and uses the GitHub
environment `aks`.

The job:

1. Checks the required repository variables and environment secrets.
2. Reads the pinned Terraform version from `.terraform-version`.
3. Runs `terraform fmt -check`, `terraform init` with remote backend config,
   `terraform validate`, a saved `terraform plan`, and `terraform apply` of that
   saved plan.
4. Reads the Terraform outputs.
5. Logs in to Azure with GitHub OIDC, pushes both `linux/amd64` images to ACR
   with the commit SHA as the tag, and connects to AKS with non-interactive
   `kubelogin` Azure CLI authentication.
6. Installs KEDA chart `2.21.1` in `kube-system` with Azure workload identity.
7. Renders a private values overlay from the Terraform outputs and environment
   secrets, then runs `helm upgrade --install` with `--atomic`.

The workflow has `contents: read` and `id-token: write` only. It has a
non-cancelling concurrency group. It never uses a client secret, a storage key
or a Service Bus connection string.

## 2. One-time bootstrap

### 2.1 Prerequisites

- Azure CLI logged in to the target subscription.
- Permission to create an Entra app registration and service principal.
- `Contributor` and `User Access Administrator` on the target scope, or
  `Owner`.
- GitHub CLI (`gh`) authenticated to the repository, for the repository
  variables.
- Terraform 1.15.8 for local checks. The workflow installs the same version
  from `.terraform-version`.
- Helm 3.16 or later and Docker for local checks.
- The `Microsoft.ContainerService`, `Microsoft.ContainerRegistry`,
  `Microsoft.ServiceBus`, `Microsoft.Storage` and `Microsoft.DBforPostgreSQL`
  resource providers registered in the subscription. Runbook section 3 has
  the check.

The bootstrap creates resources outside the application Terraform state. It is
not run by the deploy workflow.

### 2.2 Run the bootstrap

From the repository root:

```bash
export SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
export GITHUB_REPOSITORY="salmanprottoy/stratum"
export STATE_STORAGE_ACCOUNT="stratumtfstate$(openssl rand -hex 4)"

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
| `APP_NAME` | `stratum-github-deploy` | Entra app display name |
| `DEPLOY_SCOPE` | subscription | Role scope for the deploy principal |

The script:

- Creates the state resource group, storage account and private container. It
  disables blob public access on the account and sets any existing container
  to private.
- Disables shared-key access on the state account. Terraform uses Entra ID
  auth.
- Reuses `AZURE_CLIENT_ID` from the environment or the repository variable when
  present. If neither is set, it creates a new Entra app and service principal
  and prints the client ID. It never selects an app by display name.
- Creates a federated credential with subject
  `repo:<owner>/<repo>:environment:aks`.
- Grants the deploy principal `Contributor` and
  `User Access Administrator` on `DEPLOY_SCOPE`, and
  `Storage Blob Data Contributor` on the state container.
- Sets these repository variables with `gh variable set`:
  `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`,
  `AZURE_DEPLOY_PRINCIPAL_OBJECT_ID`, `TF_STATE_RESOURCE_GROUP`,
  `TF_STATE_STORAGE_ACCOUNT`, `TF_STATE_CONTAINER`, `TF_STATE_KEY`.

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

The PostgreSQL password must have 8 to 128 characters and at least three of:
uppercase, lowercase, digits and symbols. The render script URL-encodes it.

### 2.5 Optional repository variables

The workflow reads these repository variables:

| Variable | Default | Purpose |
|---|---|---|
| `EMBEDDING_PROVIDER` | `fake` | `fake` or `openai` |
| `LLM_PROVIDER` | `fake` | `fake` or `openai` |
| `EMBEDDING_BASE_URL` | `https://api.openai.com/v1` | Embedding endpoint |
| `EMBEDDING_MODEL` | `text-embedding-3-small` | Embedding model |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | LLM endpoint |
| `LLM_MODEL` | `gpt-4o-mini` | LLM model |
| `OTEL_ENDPOINT` | empty | OTLP endpoint; empty disables export |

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
push `latest`. The Terraform plan is saved and the same plan is applied; there
is no `-auto-approve` path.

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
az login
az aks install-cli --kubelogin-version v0.2.22
az aks get-credentials --resource-group "$RESOURCE_GROUP" \
  --name "$CLUSTER_NAME" --overwrite-existing
kubelogin convert-kubeconfig -l azurecli
```

Record these items in [ticket 34](../../.scratch/stratum/issues/34-aks-deployment.md):

- Workflow run URL, commit SHA and environment approval.
- Terraform plan/apply result and the state key.
- Both image tags and digests:
  ```bash
  az acr repository show --name "$ACR_NAME" \
    --image stratum/ingest-api:"$GITHUB_SHA" --query digest -o tsv
  az acr repository show --name "$ACR_NAME" \
    --image stratum/ai-worker:"$GITHUB_SHA" --query digest -o tsv
  ```
- KEDA chart version and the `keda-operator` service account annotations.
- Helm release status and the migrate and seed Job results:
  ```bash
  helm history "$RELEASE_NAME" -n "$NAMESPACE"
  kubectl -n "$NAMESPACE" get pods,jobs,scaledobject
  ```
- The live upload, `INDEXED`, search, malformed-PDF `FAILED` and dead-letter
  checks in runbook section 10.
- Worker scale-out and scale-in.

The API has no Ingress. Use a port-forward for the live checks:

```bash
kubectl -n "$NAMESPACE" port-forward \
  "svc/${RELEASE_NAME}-stratum-api" 8080:8080
```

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
  public access disabled, and the state container is private. The state
  contains the PostgreSQL admin password, so access is limited to the deploy
  principal and operators.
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

The bootstrap roles are broad because Terraform creates the resource group and
role assignments. For production, split plan and apply identities and review
the role scope. The current module creates the resource group, so a narrower
scope needs an import or a module change. That is future work.

## 6. Rollback

The workflow does not destroy resources. Choose the smallest rollback:

| Trigger | Action |
|---|---|
| Bad application revision | `helm rollback <release> <revision> -n <namespace>` |
| Bad values or failed first install | `--atomic` removes the failed release; fix the values and rerun |
| Bad upgrade | `--atomic` rolls back to the previous successful revision; fix the values and rerun |
| Bad image | Rerun the workflow on a commit with a good image, or install the previous tag |
| Queue backlog or worker loop | Pause KEDA, stop the API, fix the worker |
| Whole environment | Uninstall the chart, then `terraform destroy` with the remote backend |

A Helm rollback does not run the migration hook. Roll back the application only
when the old code works with the current schema. The migration hook is
`pre-install,pre-upgrade` only.

## 7. Troubleshooting

| Symptom | Check |
|---|---|
| Azure login fails | The federated credential subject must be `repo:<owner>/<repo>:environment:aks`; the environment must be `aks`; the issuer must be `https://token.actions.githubusercontent.com` |
| Terraform backend 403 | The deploy principal and any local operator need `Storage Blob Data Contributor` on the state container; the backend needs `use_azuread_auth = true` |
| ACR push 403 | The `AcrPush` assignment may still be propagating; check the ACR scope and the deploy principal object ID |
| AKS `Forbidden` | The `Azure Kubernetes Service RBAC Cluster Admin` assignment may still be propagating; the workflow retries `kubectl get nodes` for five minutes |
| KEDA does not scale | Check the `keda-operator` service account annotations, the KEDA federated credential and the queue role assignments |
| Helm hook fails | Read the migrate and seed Job logs; `--atomic` removes a failed first install and rolls back a failed upgrade |
| Preflight fails | A repository variable or environment secret is missing; the error names it without printing the value |

## 8. Known limits

- The workflow and bootstrap have not run against Azure. The live evidence is
  still open in ticket 34.
- There is no image scan before the push.
- PostgreSQL is public with the Azure-services firewall rule; there is no
  private endpoint or delegated subnet.
- The chart has no Ingress or TLS.
- Terraform does not install the observability stack. `OTEL_ENDPOINT` defaults
  to empty.
- KEDA can ask for 10 workers, but the cluster has two fixed nodes and no
  cluster autoscaler.
- The state account and OIDC app are bootstrap resources, not managed by the
  application Terraform.
- The deploy principal has broad subscription roles. Split plan/apply
  identities and narrow the scope for production.
- The seed key is stored in the Helm release Secret and the seed Job. Delete
  the Job after the first run; key rotation is parked.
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
