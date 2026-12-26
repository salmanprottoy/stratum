#!/usr/bin/env bash
# Bootstrap Azure remote state and GitHub OIDC for the deploy workflow.
#
# This is a one-time operator step. It creates a private state container,
# an Entra app with a federated credential for the GitHub environment, and
# the roles the deploy principal needs. It never creates a client secret.
set -euo pipefail

usage() {
  cat <<'EOF'
Usage:
  SUBSCRIPTION_ID=<id> GITHUB_REPOSITORY=<owner/repo> \
  STATE_STORAGE_ACCOUNT=<globally-unique-name> \
  ./scripts/ci/bootstrap_azure_oidc.sh

Required environment:
  SUBSCRIPTION_ID          Azure subscription to deploy into
  GITHUB_REPOSITORY        GitHub owner/repo, for example salmanprottoy/stratum
  STATE_STORAGE_ACCOUNT    Globally unique lowercase state account (3-24 chars)
  BUDGET_ALERT_EMAIL       Email address that receives Azure budget alerts

Optional environment:
  AZURE_CLIENT_ID          Existing Entra app client ID to reuse; otherwise the
                           repository variable or a new app is used
  GITHUB_ENVIRONMENT       GitHub environment name (default: aks)
  AZURE_LOCATION           Azure region (default: westeurope)
  STATE_RESOURCE_GROUP     State resource group (default: stratum-tfstate)
  STATE_CONTAINER          State container (default: tfstate)
  STATE_KEY                Terraform state key (default: stratum/azure.tfstate)
  STATE_LOCK_NAME          State resource group lock name (default: stratum-state-protect)
  MONTHLY_BUDGET_AMOUNT    Monthly Azure budget amount, at least 1 (default: 100)
  API_HOSTNAME             Optional AKS environment variable for public API DNS hostname
  ACME_EMAIL               Optional AKS environment variable for ACME certificate email
  ENABLE_EDGE_DIAGNOSTICS  Optional AKS environment variable: true or false
  ALERT_WEBHOOK_URL        Optional AKS environment secret: https:// webhook URL
  APP_NAME                 Entra app display name (default: stratum-github-deploy)
  DEPLOY_SCOPE             Role scope (default: /subscriptions/$SUBSCRIPTION_ID)

The script needs an operator with Contributor and User Access Administrator
on DEPLOY_SCOPE, permission to create subscription budgets, and permission to
create Entra app registrations. It uses the Azure CLI and, when available, the
GitHub CLI to set repository variables.
EOF
}

require() {
  local name="$1"
  if [ -z "${!name:-}" ]; then
    echo "error: $name is required" >&2
    usage >&2
    exit 1
  fi
}

SUBSCRIPTION_ID="${SUBSCRIPTION_ID:-}"
GITHUB_REPOSITORY="${GITHUB_REPOSITORY:-}"
GITHUB_ENVIRONMENT="${GITHUB_ENVIRONMENT:-aks}"
AZURE_LOCATION="${AZURE_LOCATION:-westeurope}"
STATE_RESOURCE_GROUP="${STATE_RESOURCE_GROUP:-stratum-tfstate}"
STATE_STORAGE_ACCOUNT="${STATE_STORAGE_ACCOUNT:-}"
STATE_CONTAINER="${STATE_CONTAINER:-tfstate}"
STATE_KEY="${STATE_KEY:-stratum/azure.tfstate}"
STATE_LOCK_NAME="${STATE_LOCK_NAME:-stratum-state-protect}"
BUDGET_ALERT_EMAIL="${BUDGET_ALERT_EMAIL:-}"
MONTHLY_BUDGET_AMOUNT="${MONTHLY_BUDGET_AMOUNT:-100}"
API_HOSTNAME="${API_HOSTNAME:-}"
ACME_EMAIL="${ACME_EMAIL:-}"
ENABLE_EDGE_DIAGNOSTICS="${ENABLE_EDGE_DIAGNOSTICS:-}"
ALERT_WEBHOOK_URL="${ALERT_WEBHOOK_URL:-}"
APP_NAME="${APP_NAME:-stratum-github-deploy}"
DEPLOY_SCOPE="${DEPLOY_SCOPE:-}"

require SUBSCRIPTION_ID
require GITHUB_REPOSITORY
require STATE_STORAGE_ACCOUNT
require BUDGET_ALERT_EMAIL

if ! command -v az >/dev/null 2>&1; then
  echo "error: Azure CLI (az) is required" >&2
  exit 1
fi
if [[ ! "$GITHUB_REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]]; then
  echo "error: GITHUB_REPOSITORY must be owner/repo" >&2
  exit 1
fi
if [[ ! "$GITHUB_ENVIRONMENT" =~ ^[A-Za-z0-9_.-]+$ ]]; then
  echo "error: GITHUB_ENVIRONMENT contains unsupported characters" >&2
  exit 1
fi
if [[ ! "$STATE_STORAGE_ACCOUNT" =~ ^[a-z0-9]{3,24}$ ]]; then
  echo "error: STATE_STORAGE_ACCOUNT must be 3-24 lowercase letters or digits" >&2
  exit 1
fi
if [[ ! "$STATE_RESOURCE_GROUP" =~ ^[A-Za-z0-9._-]{1,90}$ ]]; then
  echo "error: STATE_RESOURCE_GROUP contains unsupported characters" >&2
  exit 1
fi
if [[ ! "$STATE_CONTAINER" =~ ^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$ ]]; then
  echo "error: STATE_CONTAINER must be 3-63 lowercase letters, digits or hyphens" >&2
  exit 1
fi
if [[ ! "$STATE_KEY" =~ ^[A-Za-z0-9._/-]+$ ]]; then
  echo "error: STATE_KEY contains unsupported characters" >&2
  exit 1
fi
if [[ ! "$STATE_LOCK_NAME" =~ ^[A-Za-z0-9._-]{1,90}$ ]]; then
  echo "error: STATE_LOCK_NAME must be 1-90 letters, digits, dots, underscores or hyphens" >&2
  exit 1
fi
if [[ ! "$BUDGET_ALERT_EMAIL" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]; then
  echo "error: BUDGET_ALERT_EMAIL must be an email address" >&2
  exit 1
fi
BUDGET_INTEGER="${MONTHLY_BUDGET_AMOUNT%%.*}"
if [[ ! "$MONTHLY_BUDGET_AMOUNT" =~ ^[0-9]+([.][0-9]+)?$ ]] || [ "$((10#$BUDGET_INTEGER))" -lt 1 ]; then
  echo "error: MONTHLY_BUDGET_AMOUNT must be at least 1" >&2
  exit 1
fi
if [ -n "$API_HOSTNAME" ] && [[ ! "$API_HOSTNAME" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]; then
  echo "error: API_HOSTNAME must be a lowercase DNS hostname with at least one dot and no scheme, port or path" >&2
  exit 1
fi
if [ -n "$ACME_EMAIL" ] && [[ ! "$ACME_EMAIL" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]; then
  echo "error: ACME_EMAIL must be a valid email address" >&2
  exit 1
fi
if [ -n "$ENABLE_EDGE_DIAGNOSTICS" ] && [ "$ENABLE_EDGE_DIAGNOSTICS" != "true" ] && [ "$ENABLE_EDGE_DIAGNOSTICS" != "false" ]; then
  echo "error: ENABLE_EDGE_DIAGNOSTICS must be true or false" >&2
  exit 1
fi
if [ -n "$ALERT_WEBHOOK_URL" ] && [[ ! "$ALERT_WEBHOOK_URL" =~ ^https://[^[:space:]]+$ ]]; then
  echo "error: ALERT_WEBHOOK_URL must be an https URL with no spaces" >&2
  exit 1
fi

DEPLOY_SCOPE="${DEPLOY_SCOPE:-/subscriptions/$SUBSCRIPTION_ID}"
if [[ "$DEPLOY_SCOPE" != /subscriptions/* ]]; then
  echo "error: DEPLOY_SCOPE must start with /subscriptions/" >&2
  exit 1
fi

umask 077
TMP_DIR="$(mktemp -d)"

disable_shared_key() {
  az storage account update \
    --name "$STATE_STORAGE_ACCOUNT" \
    --resource-group "$STATE_RESOURCE_GROUP" \
    --allow-shared-key-access false \
    --output none
}

cleanup() {
  disable_shared_key >/dev/null 2>&1 || true
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

az account set --subscription "$SUBSCRIPTION_ID"
TENANT_ID="$(az account show --query tenantId -o tsv)"

echo "Creating the state resource group and storage account..."
az group create \
  --name "$STATE_RESOURCE_GROUP" \
  --location "$AZURE_LOCATION" \
  --output none

if ! az storage account show \
  --name "$STATE_STORAGE_ACCOUNT" \
  --resource-group "$STATE_RESOURCE_GROUP" \
  --output none 2>/dev/null; then
  az storage account create \
    --name "$STATE_STORAGE_ACCOUNT" \
    --resource-group "$STATE_RESOURCE_GROUP" \
    --location "$AZURE_LOCATION" \
    --sku Standard_LRS \
    --kind StorageV2 \
    --min-tls-version TLS1_2 \
    --https-only true \
    --allow-blob-public-access false \
    --allow-shared-key-access true \
    --output none
fi

# The container is created with the account key, then shared-key access is
# disabled. Terraform and the workflow use Entra ID auth only.
az storage account update \
  --name "$STATE_STORAGE_ACCOUNT" \
  --resource-group "$STATE_RESOURCE_GROUP" \
  --allow-blob-public-access false \
  --allow-shared-key-access true \
  --output none
if ! az storage container show \
  --account-name "$STATE_STORAGE_ACCOUNT" \
  --name "$STATE_CONTAINER" \
  --auth-mode key \
  --output none 2>/dev/null; then
  az storage container create \
    --account-name "$STATE_STORAGE_ACCOUNT" \
    --name "$STATE_CONTAINER" \
    --auth-mode key \
    --public-access off \
    --output none
fi
# Existing containers can still be public even when the account exists.
az storage container set-permission \
  --account-name "$STATE_STORAGE_ACCOUNT" \
  --name "$STATE_CONTAINER" \
  --public-access off \
  --auth-mode key \
  --output none
disable_shared_key

echo "Enabling blob versioning and soft delete for the Terraform state account..."
az storage account blob-service-properties update \
  --account-name "$STATE_STORAGE_ACCOUNT" \
  --resource-group "$STATE_RESOURCE_GROUP" \
  --enable-versioning true \
  --enable-delete-retention true \
  --delete-retention-days 30 \
  --output none

echo "Protecting the Terraform state resource group with a CanNotDelete lock..."
if ! STATE_GROUP_ID="$(az group show \
  --name "$STATE_RESOURCE_GROUP" \
  --query id \
  -o tsv)"; then
  echo "error: failed to resolve state resource group ID; refusing to create a lock" >&2
  exit 1
fi
STATE_LOCK_ID="${STATE_GROUP_ID}/providers/Microsoft.Authorization/locks/${STATE_LOCK_NAME}"
if ! EXISTING_STATE_LOCK_LEVEL="$(az lock list \
  --resource-group "$STATE_RESOURCE_GROUP" \
  --query "[?id=='${STATE_LOCK_ID}'].level | [0]" \
  -o tsv)"; then
  echo "error: failed to read existing state resource group locks; refusing to create a lock" >&2
  exit 1
fi
if [ -z "$EXISTING_STATE_LOCK_LEVEL" ]; then
  az lock create \
    --name "$STATE_LOCK_NAME" \
    --resource-group "$STATE_RESOURCE_GROUP" \
    --lock-type CanNotDelete \
    --notes "Protects Stratum Terraform state from accidental deletion." \
    --output none
elif [ "$EXISTING_STATE_LOCK_LEVEL" != "CanNotDelete" ]; then
  echo "error: lock $STATE_LOCK_NAME has level $EXISTING_STATE_LOCK_LEVEL; expected CanNotDelete" >&2
  exit 1
fi

STATE_CONTAINER_ID="/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${STATE_RESOURCE_GROUP}/providers/Microsoft.Storage/storageAccounts/${STATE_STORAGE_ACCOUNT}/blobServices/default/containers/${STATE_CONTAINER}"

echo "Resolving the Entra app and service principal..."
APP_ID="${AZURE_CLIENT_ID:-}"
if [ -z "$APP_ID" ] && command -v gh >/dev/null 2>&1; then
  APP_ID="$(gh variable get AZURE_CLIENT_ID --repo "$GITHUB_REPOSITORY" 2>/dev/null || true)"
fi
if [ -n "$APP_ID" ]; then
  echo "Using existing Entra app ${APP_ID}..."
  APP_OBJECT_ID="$(az ad app show --id "$APP_ID" --query id -o tsv)"
else
  echo "No existing AZURE_CLIENT_ID; creating a new Entra app..."
  echo "Pass AZURE_CLIENT_ID on reruns to reuse the same app."
  APP_ID="$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)"
  APP_OBJECT_ID="$(az ad app show --id "$APP_ID" --query id -o tsv)"
fi
if ! az ad sp show --id "$APP_ID" --output none 2>/dev/null; then
  az ad sp create --id "$APP_ID" --output none
fi
SP_OBJECT_ID="$(az ad sp show --id "$APP_ID" --query id -o tsv)"

SUBJECT="repo:${GITHUB_REPOSITORY}:environment:${GITHUB_ENVIRONMENT}"
CREDENTIAL_NAME="github-${GITHUB_ENVIRONMENT}"
EXISTING_SUBJECT="$(az ad app federated-credential list \
  --id "$APP_OBJECT_ID" \
  --query "[?name=='${CREDENTIAL_NAME}'].subject | [0]" \
  -o tsv)"
if [ -n "$EXISTING_SUBJECT" ]; then
  if [ "$EXISTING_SUBJECT" != "$SUBJECT" ]; then
    echo "error: federated credential ${CREDENTIAL_NAME} has subject ${EXISTING_SUBJECT}; expected ${SUBJECT}" >&2
    exit 1
  fi
else
  cat > "$TMP_DIR/federated-credential.json" <<EOF
{
  "name": "${CREDENTIAL_NAME}",
  "issuer": "https://token.actions.githubusercontent.com",
  "subject": "${SUBJECT}",
  "description": "GitHub Actions environment ${GITHUB_ENVIRONMENT} for ${GITHUB_REPOSITORY}",
  "audiences": ["api://AzureADTokenExchange"]
}
EOF
  az ad app federated-credential create \
    --id "$APP_OBJECT_ID" \
    --parameters "$TMP_DIR/federated-credential.json" \
    --output none
fi

assign_role() {
  local role="$1"
  local scope="$2"
  if [ -z "$(az role assignment list \
    --assignee "$SP_OBJECT_ID" \
    --scope "$scope" \
    --role "$role" \
    --query "[].id" \
    -o tsv)" ]; then
    az role assignment create \
      --assignee-object-id "$SP_OBJECT_ID" \
      --assignee-principal-type ServicePrincipal \
      --role "$role" \
      --scope "$scope" \
      --output none
  fi
}

echo "Assigning deploy principal roles..."
assign_role "Contributor" "$DEPLOY_SCOPE"
assign_role "User Access Administrator" "$DEPLOY_SCOPE"
assign_role "Storage Blob Data Contributor" "$STATE_CONTAINER_ID"

VARIABLES_STATUS="Set BUDGET_ALERT_EMAIL and MONTHLY_BUDGET_AMOUNT with gh variable set; the bootstrap did not set them because gh was not available."
if command -v gh >/dev/null 2>&1; then
  echo "Setting GitHub repository variables..."
  gh variable set AZURE_CLIENT_ID --body "$APP_ID" --repo "$GITHUB_REPOSITORY"
  gh variable set AZURE_TENANT_ID --body "$TENANT_ID" --repo "$GITHUB_REPOSITORY"
  gh variable set AZURE_SUBSCRIPTION_ID --body "$SUBSCRIPTION_ID" --repo "$GITHUB_REPOSITORY"
  gh variable set AZURE_DEPLOY_PRINCIPAL_OBJECT_ID --body "$SP_OBJECT_ID" --repo "$GITHUB_REPOSITORY"
  gh variable set TF_STATE_RESOURCE_GROUP --body "$STATE_RESOURCE_GROUP" --repo "$GITHUB_REPOSITORY"
  gh variable set TF_STATE_STORAGE_ACCOUNT --body "$STATE_STORAGE_ACCOUNT" --repo "$GITHUB_REPOSITORY"
  gh variable set TF_STATE_CONTAINER --body "$STATE_CONTAINER" --repo "$GITHUB_REPOSITORY"
  gh variable set TF_STATE_KEY --body "$STATE_KEY" --repo "$GITHUB_REPOSITORY"
  gh variable set BUDGET_ALERT_EMAIL --body "$BUDGET_ALERT_EMAIL" --repo "$GITHUB_REPOSITORY"
  gh variable set MONTHLY_BUDGET_AMOUNT --body "$MONTHLY_BUDGET_AMOUNT" --repo "$GITHUB_REPOSITORY"

  if gh api "repos/${GITHUB_REPOSITORY}/environments/${GITHUB_ENVIRONMENT}" >/dev/null 2>&1; then
    echo "GitHub environment ${GITHUB_ENVIRONMENT} exists."
    if [ -n "$API_HOSTNAME" ]; then
      gh variable set API_HOSTNAME --body "$API_HOSTNAME" --env "$GITHUB_ENVIRONMENT" --repo "$GITHUB_REPOSITORY"
    fi
    if [ -n "$ACME_EMAIL" ]; then
      gh variable set ACME_EMAIL --body "$ACME_EMAIL" --env "$GITHUB_ENVIRONMENT" --repo "$GITHUB_REPOSITORY"
    fi
    if [ -n "$ENABLE_EDGE_DIAGNOSTICS" ]; then
      gh variable set ENABLE_EDGE_DIAGNOSTICS --body "$ENABLE_EDGE_DIAGNOSTICS" --env "$GITHUB_ENVIRONMENT" --repo "$GITHUB_REPOSITORY"
    fi
    if [ -n "$ALERT_WEBHOOK_URL" ]; then
      printf '%s' "$ALERT_WEBHOOK_URL" | gh secret set ALERT_WEBHOOK_URL --env "$GITHUB_ENVIRONMENT" --repo "$GITHUB_REPOSITORY"
    fi
  else
    echo "Create the GitHub environment ${GITHUB_ENVIRONMENT} with required reviewers and deployment branches limited to main."
    if [ -n "$API_HOSTNAME" ] || [ -n "$ACME_EMAIL" ] || [ -n "$ENABLE_EDGE_DIAGNOSTICS" ] || [ -n "$ALERT_WEBHOOK_URL" ]; then
      echo "Then rerun with API_HOSTNAME/ACME_EMAIL/ENABLE_EDGE_DIAGNOSTICS/ALERT_WEBHOOK_URL or set them on environment ${GITHUB_ENVIRONMENT} manually."
    fi
  fi
  VARIABLES_STATUS="The bootstrap set BUDGET_ALERT_EMAIL and MONTHLY_BUDGET_AMOUNT. Change them with gh variable set if needed."
else
  echo "gh not found. Set these repository variables manually:"
  printf '  AZURE_CLIENT_ID=%s\n' "$APP_ID"
  printf '  AZURE_TENANT_ID=%s\n' "$TENANT_ID"
  printf '  AZURE_SUBSCRIPTION_ID=%s\n' "$SUBSCRIPTION_ID"
  printf '  AZURE_DEPLOY_PRINCIPAL_OBJECT_ID=%s\n' "$SP_OBJECT_ID"
  printf '  TF_STATE_RESOURCE_GROUP=%s\n' "$STATE_RESOURCE_GROUP"
  printf '  TF_STATE_STORAGE_ACCOUNT=%s\n' "$STATE_STORAGE_ACCOUNT"
  printf '  TF_STATE_CONTAINER=%s\n' "$STATE_CONTAINER"
  printf '  TF_STATE_KEY=%s\n' "$STATE_KEY"
  printf '  BUDGET_ALERT_EMAIL=%s\n' "$BUDGET_ALERT_EMAIL"
  printf '  MONTHLY_BUDGET_AMOUNT=%s\n' "$MONTHLY_BUDGET_AMOUNT"
fi

cat <<EOF

Bootstrap complete.

Azure client ID:       ${APP_ID}
Azure tenant ID:       ${TENANT_ID}
Azure subscription ID: ${SUBSCRIPTION_ID}
Deploy principal ID:   ${SP_OBJECT_ID}
OIDC subject:          ${SUBJECT}
State account:         ${STATE_STORAGE_ACCOUNT}
State container:       ${STATE_CONTAINER}
State key:             ${STATE_KEY}
State lock:            ${STATE_LOCK_NAME} (CanNotDelete)
Budget alert email:    ${BUDGET_ALERT_EMAIL}
Monthly budget:        ${MONTHLY_BUDGET_AMOUNT}

Next steps:
1. Create the GitHub environment ${GITHUB_ENVIRONMENT} with required reviewers
   and deployment branches limited to main.
2. Set these environment secrets (never commit them):
     gh secret set POSTGRES_ADMIN_PASSWORD --env ${GITHUB_ENVIRONMENT} --repo ${GITHUB_REPOSITORY}
     gh secret set SEED_API_KEY --env ${GITHUB_ENVIRONMENT} --repo ${GITHUB_REPOSITORY}
     gh secret set OPENAI_API_KEY --env ${GITHUB_ENVIRONMENT} --repo ${GITHUB_REPOSITORY} # only when a provider is openai
3. ${VARIABLES_STATUS}
   Set the optional repository variables EMBEDDING_PROVIDER, LLM_PROVIDER,
   EMBEDDING_BASE_URL, EMBEDDING_MODEL, LLM_BASE_URL, LLM_MODEL and
   OTEL_ENDPOINT. The providers default to fake.
4. Run the deploy workflow from main and approve the ${GITHUB_ENVIRONMENT} environment.
EOF
