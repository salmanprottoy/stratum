#!/usr/bin/env python3
"""Static guardrails for the GitHub OIDC deploy workflow.

The checks run without Azure credentials. They reject a static Azure
credential, a non-OIDC login, a missing remote backend, an unsaved plan, a
mutable image tag, a missing environment guard and an unsafe Helm release.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Callable, List, Optional

from check_deploy_safety import _find_step, _step_code, _step_condition_errors

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = Path(".github/workflows/deploy.yml")
BOOTSTRAP = Path("scripts/ci/bootstrap_azure_oidc.sh")
VERSIONS = Path("infra/terraform/azure/versions.tf")
MAIN = Path("infra/terraform/azure/main.tf")
OUTPUTS = Path("infra/terraform/azure/outputs.tf")
TARGET_CHECKER = Path("scripts/ci/check_prometheus_targets.py")
PLAN_GUARD = Path("scripts/ci/check_terraform_plan.py")

SECRET_NAMES = ("POSTGRES_ADMIN_PASSWORD", "SEED_API_KEY", "OPENAI_API_KEY")


def check_workflow_text(text: str) -> List[str]:
    errors: List[str] = []

    if not re.search(r"(?m)^on:\s*$", text):
        errors.append("workflow: missing top-level on block")
    if not re.search(r"(?m)^  workflow_dispatch:\s*$", text):
        errors.append("workflow: workflow_dispatch is required")
    for trigger in ("push", "pull_request", "pull_request_target"):
        if re.search(rf"(?m)^  {trigger}:\s*$", text):
            errors.append(
                f"workflow: {trigger} must not trigger a deployment; use workflow_dispatch only"
            )

    if not re.search(r"(?m)^permissions:\s*\n  contents:\s*read\s*$", text):
        errors.append("workflow: top-level permissions must be contents: read")
    if re.search(r"(?m)^\s+contents:\s*write\s*$", text):
        errors.append("workflow: contents: write is not allowed")
    if "write-all" in text:
        errors.append("workflow: permissions: write-all is not allowed")

    if not re.search(
        r"(?m)^concurrency:\s*\n  group:\s*\S+\s*\n  cancel-in-progress:\s*false\s*$",
        text,
    ):
        errors.append(
            "workflow: concurrency must use a group and cancel-in-progress: false"
        )

    if not re.search(
        r"(?m)^    if:\s*github\.ref\s*==\s*'refs/heads/main'\s*$", text
    ):
        errors.append("workflow: job must be guarded to refs/heads/main")
    if not re.search(r"(?m)^    environment:\s*\n      name:\s*aks\s*$", text):
        errors.append("workflow: job must use the aks environment")
    if not re.search(r"(?m)^    timeout-minutes:\s*\d+\s*$", text):
        errors.append("workflow: job must set timeout-minutes")
    if not re.search(r"(?m)^    permissions:\s*\n      contents:\s*read\s*\n      id-token:\s*write\s*$", text):
        errors.append(
            "workflow: job permissions must be contents: read and id-token: write"
        )

    for key in ("ARM_USE_OIDC", "ARM_USE_AZUREAD"):
        if not re.search(rf'(?m)^      {key}:\s*"true"\s*$', text):
            errors.append(f"workflow: {key} must be true")
    for key, variable in (
        ("ARM_CLIENT_ID", "AZURE_CLIENT_ID"),
        ("ARM_TENANT_ID", "AZURE_TENANT_ID"),
        ("ARM_SUBSCRIPTION_ID", "AZURE_SUBSCRIPTION_ID"),
    ):
        if not re.search(
            rf"(?m)^      {key}:\s*\$\{{\{{\s*vars\.{variable}\s*\}}\}}\s*$",
            text,
        ):
            errors.append(f"workflow: {key} must come from vars.{variable}")

    for action in (
        "actions/checkout@",
        "hashicorp/setup-terraform@",
        "azure/login@",
        "azure/setup-helm@",
    ):
        if f"uses: {action}" not in text:
            errors.append(f"workflow: uses: {action}<sha> is required")
    for input_name in ("client-id", "tenant-id", "subscription-id"):
        if not re.search(
            rf"(?m)^          {input_name}:\s*\$\{{\{{\s*vars\.AZURE_",
            text,
        ):
            errors.append(
                f"workflow: azure/login must pass {input_name} from a repository variable"
            )

    for forbidden in (
        "creds:",
        "AZURE_CREDENTIALS",
        "ARM_CLIENT_SECRET",
        "AZURE_CLIENT_SECRET",
        "client-secret",
    ):
        if forbidden in text:
            errors.append(
                f"workflow: static Azure credential marker {forbidden!r} is not allowed"
            )

    if 'cat "$GITHUB_WORKSPACE/.terraform-version"' not in text:
        errors.append("workflow: Terraform version must come from .terraform-version")
    if "terraform fmt -check -recursive" not in text:
        errors.append("workflow: terraform fmt -check -recursive is required")
    if "terraform init -input=false" not in text:
        errors.append("workflow: terraform init -input=false is required")
    for fragment in (
        '-backend-config="resource_group_name=$TF_STATE_RESOURCE_GROUP"',
        '-backend-config="storage_account_name=$TF_STATE_STORAGE_ACCOUNT"',
        '-backend-config="container_name=$TF_STATE_CONTAINER"',
        '-backend-config="key=$TF_STATE_KEY"',
    ):
        if fragment not in text:
            errors.append(f"workflow: remote backend config is missing {fragment}")
    if "terraform validate" not in text:
        errors.append("workflow: terraform validate is required")
    if "terraform plan" not in text or '-out="$RUNNER_TEMP/stratum.tfplan"' not in text:
        errors.append(
            "workflow: terraform plan must save $RUNNER_TEMP/stratum.tfplan"
        )
    if "terraform apply" not in text:
        errors.append("workflow: terraform apply is required")
    elif not re.search(r'terraform apply[^\n]*"\$RUNNER_TEMP/stratum\.tfplan"', text):
        errors.append(
            "workflow: terraform apply must apply $RUNNER_TEMP/stratum.tfplan"
        )
    if re.search(r"terraform apply[^\n]*-auto-approve", text):
        errors.append("workflow: terraform apply must not use -auto-approve")
    plan_guard = "scripts/ci/check_terraform_plan.py"
    guard_name = "Check Terraform plan for destructive changes"
    guard_step = _find_step(text, guard_name)
    plan_out = text.find('-out="$RUNNER_TEMP/stratum.tfplan"')
    apply_pos = text.find("terraform apply -input=false")
    if guard_step is None:
        errors.append(
            "workflow: destructive-plan guard step is required before terraform apply"
        )
    else:
        guard_pos = guard_step.start()
        if plan_out == -1 or guard_pos < plan_out:
            errors.append(
                "workflow: destructive-plan guard must run after terraform plan saves the plan"
            )
        if apply_pos == -1 or guard_pos > apply_pos:
            errors.append(
                "workflow: destructive-plan guard must run before terraform apply"
            )
        errors.extend(_step_condition_errors(guard_name, guard_step.group(0)))
        expected_guard = [
            "set -euo pipefail",
            "umask 077",
            "trap 'rm -f \"$RUNNER_TEMP/stratum-plan.json\"' EXIT",
            'terraform show -json "$RUNNER_TEMP/stratum.tfplan" > "$RUNNER_TEMP/stratum-plan.json"',
            f'python3 "$GITHUB_WORKSPACE/{plan_guard}" "$RUNNER_TEMP/stratum-plan.json"',
        ]
        if _step_code(guard_step).splitlines() != expected_guard:
            errors.append(
                "workflow: destructive-plan guard step must run exactly these top-level "
                "commands with errexit active: set -euo pipefail, umask 077, the plan "
                "cleanup trap, terraform show -json on the saved plan to "
                "$RUNNER_TEMP/stratum-plan.json, and "
                f"{plan_guard} on $RUNNER_TEMP/stratum-plan.json"
            )
    if "terraform output -json" not in text:
        errors.append("workflow: terraform output -json is required")

    if 'az acr login --name "$ACR_NAME"' not in text:
        errors.append("workflow: az acr login is required")
    if text.count("--platform linux/amd64") < 2:
        errors.append("workflow: both images must build for linux/amd64")
    for dockerfile in ("services/ingest-api/Dockerfile", "services/ai-worker/Dockerfile"):
        if dockerfile not in text:
            errors.append(f"workflow: missing image build for {dockerfile}")
    for repository in ("stratum/ingest-api", "stratum/ai-worker"):
        if not re.search(
            rf"docker push[^\n]*{re.escape(repository)}:\$IMAGE_TAG", text
        ):
            errors.append(
                f"workflow: docker push for {repository} must use $IMAGE_TAG"
            )
    if not re.search(r"(?m)^      IMAGE_TAG:\s*\$\{\{\s*github\.sha\s*\}\}\s*$", text):
        errors.append("workflow: IMAGE_TAG must be the commit SHA")
    if re.search(r"(?m)(?::latest\b|--version\s+latest\b)", text):
        errors.append("workflow: mutable latest tags are not allowed")

    if "kedacore/keda" not in text or "--version 2.21.1" not in text:
        errors.append("workflow: KEDA chart 2.21.1 is required")
    for fragment in (
        "podIdentity.azureWorkload.enabled=true",
        'podIdentity.azureWorkload.clientId="$KEDA_CLIENT_ID"',
        'podIdentity.azureWorkload.tenantId="$TENANT_ID"',
    ):
        if fragment not in text:
            errors.append(f"workflow: KEDA workload identity setting is missing {fragment}")
    if "az aks get-credentials" not in text:
        errors.append("workflow: az aks get-credentials is required")
    if "az aks install-cli" not in text or "--kubelogin-version v0.2.22" not in text:
        errors.append(
            "workflow: kubelogin v0.2.22 must be installed with az aks install-cli"
        )
    if not re.search(
        r"az aks get-credentials[\s\S]*?kubelogin convert-kubeconfig -l azurecli",
        text,
    ):
        errors.append(
            "workflow: kubelogin convert-kubeconfig -l azurecli must follow az aks get-credentials"
        )
    if not re.search(
        r'(?m)^\s*echo\s+"\$HOME/\.local/bin"\s*>>\s*"\$GITHUB_PATH"\s*$',
        text,
    ):
        errors.append(
            "workflow: kubelogin install directory must be added to $GITHUB_PATH"
        )
    if "kubectl get nodes" not in text:
        errors.append("workflow: kubectl access check is required")

    if "scripts/ci/render_aks_values.py" not in text:
        errors.append("workflow: render_aks_values.py is required")
    if not re.search(
        r"helm upgrade --install[^\n]*\$RELEASE_NAME[^\n]*infra/helm/stratum", text
    ):
        errors.append("workflow: helm upgrade --install for the chart is required")
    if "infra/helm/stratum/values-aks.yaml" not in text:
        errors.append("workflow: values-aks.yaml is required")
    if '"$RUNNER_TEMP/stratum-aks-values.json"' not in text:
        errors.append("workflow: generated values overlay is required")
    if "--atomic" not in text:
        errors.append("workflow: Helm release must use --atomic")

    preflight_step = re.search(
        r"(?ms)^      - name: Check required configuration\s*$\n(.*?)(?=^      - |\Z)",
        text,
    )
    if preflight_step is None:
        errors.append(
            "workflow: Check required configuration preflight step is required"
        )
    else:
        preflight = preflight_step.group(0)
        if "ALERT_WEBHOOK_URL: ${{ secrets.ALERT_WEBHOOK_URL }}" not in preflight:
            errors.append(
                "workflow: preflight must read ALERT_WEBHOOK_URL from the environment secret"
            )
        if (
            'if [ -n "${ALERT_WEBHOOK_URL:-}" ] && [[ ! "$ALERT_WEBHOOK_URL" =~ ^https://[^[:space:]]+$ ]]; then'
            not in preflight
        ):
            errors.append(
                "workflow: preflight must reject ALERT_WEBHOOK_URL values that are not https URLs"
            )

    observability_step = re.search(
        r"(?ms)^      - name: Deploy observability stack\s*$\n(.*?)(?=^      - name: |\Z)",
        text,
    )
    if observability_step is None:
        errors.append("workflow: Deploy observability stack step is required")
    else:
        step = observability_step.group(0)
        if not re.search(
            r"helm upgrade --install[^\n]*stratum-observability[^\n]*infra/observability",
            step,
        ):
            errors.append(
                "workflow: helm upgrade --install for infra/observability is required"
            )
        if "--namespace observability" not in step:
            errors.append(
                "workflow: observability chart must use namespace observability"
            )
        if "--create-namespace" not in step:
            errors.append(
                "workflow: observability chart must use --create-namespace"
            )
        if "--atomic" not in step:
            errors.append("workflow: observability Helm release must use --atomic")
        if '--set apps.namespace="$NAMESPACE"' not in step:
            errors.append(
                "workflow: observability chart must set apps.namespace"
            )
        if '--set apps.releaseName="$RELEASE_NAME"' not in step:
            errors.append(
                "workflow: observability chart must set apps.releaseName"
            )
        if "rollout status deployment/otel-collector" not in step:
            errors.append(
                "workflow: observability step must check the otel-collector rollout"
            )
        for fragment, message in (
            (
                "ALERT_WEBHOOK_URL: ${{ secrets.ALERT_WEBHOOK_URL }}",
                "workflow: observability deploy must read ALERT_WEBHOOK_URL from the environment secret",
            ),
            (
                'if [[ ! "$ALERT_WEBHOOK_URL" =~ ^https://[^[:space:]]+$ ]]; then',
                "workflow: observability deploy must reject ALERT_WEBHOOK_URL values that are not https URLs",
            ),
            (
                "$RUNNER_TEMP/stratum-alertmanager-values.json",
                "workflow: observability deploy must write webhook values to a runner-temp file",
            ),
            (
                'config = {"alertmanager": {"webhook": {"url": url}}}',
                "workflow: observability deploy must set alertmanager.webhook.url from ALERT_WEBHOOK_URL without printing it",
            ),
            (
                '--values "$webhook_file"',
                "workflow: observability deploy must pass the webhook values file with --values \"$webhook_file\" to Helm",
            ),
        ):
            if fragment not in step:
                errors.append(message)

    app_install = re.search(
        r'helm upgrade --install[^\n]*\$RELEASE_NAME[^\n]*infra/helm/stratum',
        text,
    )
    if observability_step and app_install:
        if observability_step.start() > app_install.start():
            errors.append(
                "workflow: observability stack must deploy before the app chart"
            )

    verify_step = re.search(
        r"(?ms)^      - name: Verify observability\s*$\n(.*?)(?=^      - name: |\Z)",
        text,
    )
    if verify_step is None:
        errors.append("workflow: Verify observability step is required")
    else:
        step = verify_step.group(0)
        for fragment in (
            "kubectl -n observability get service otel-collector",
            "kubectl -n observability get service alertmanager",
            "/bin/promtool check config",
            "/bin/promtool check rules",
            "api/v1/rules",
            "api/v1/targets",
            "api/v1/alertmanagers",
            "scripts/ci/check_prometheus_targets.py",
            "--url http://127.0.0.1:19090/api/v1/targets",
            '--release "$RELEASE_NAME"',
            'get deployment "$RELEASE_NAME-stratum-api"',
            'get deployment "$RELEASE_NAME-stratum-relay"',
            '--api-replicas "$API_REPLICAS"',
            '--relay-replicas "$RELAY_REPLICAS"',
            "--timeout 60",
            "--request-timeout 5",
        ):
            if fragment not in step:
                errors.append(
                    f"workflow: Verify observability is missing {fragment}"
                )
        if "stratum-stratum-api" in step:
            errors.append(
                "workflow: Verify observability must derive target names from RELEASE_NAME"
            )
        if app_install and verify_step.start() < app_install.start():
            errors.append(
                "workflow: Verify observability must run after the app chart deploy"
            )

    if re.search(
        r"(?m)^\s*(?:-\s*)?run:\s*echo\b.*(?:"
        + "|".join(SECRET_NAMES)
        + r")",
        text,
    ):
        errors.append("workflow: secret values must not be echoed")

    for match in re.finditer(r"(?m)^\s*-?\s*uses:\s*(\S+)", text):
        reference = match.group(1)
        if "@" not in reference:
            errors.append(f"workflow: action {reference} has no version")
            continue
        ref = reference.rsplit("@", 1)[1]
        if not re.fullmatch(r"[0-9a-f]{40}", ref):
            errors.append(
                f"workflow: action {reference} must be pinned to a full commit SHA, not a floating ref"
            )

    return errors


def check_bootstrap_text(text: str) -> List[str]:
    errors: List[str] = []
    if "set -euo pipefail" not in text:
        errors.append("bootstrap: set -euo pipefail is required")
    if "https://token.actions.githubusercontent.com" not in text:
        errors.append("bootstrap: GitHub OIDC issuer is missing")
    if "repo:${GITHUB_REPOSITORY}" not in text:
        errors.append("bootstrap: federated credential must use the repository")
    if "environment:${GITHUB_ENVIRONMENT}" not in text:
        errors.append(
            "bootstrap: federated credential subject must use the GitHub environment"
        )
    for forbidden in (
        "credential reset",
        "--password",
        "client-secret",
        "AZURE_CREDENTIALS",
    ):
        if forbidden in text:
            errors.append(
                f"bootstrap: static credential marker {forbidden!r} is not allowed"
            )
    if "--allow-shared-key-access false" not in text:
        errors.append("bootstrap: state storage shared-key access must be disabled")
    if "--allow-blob-public-access false" not in text:
        errors.append("bootstrap: state storage must disallow blob public access")
    if "az storage container set-permission" not in text:
        errors.append(
            "bootstrap: existing state container must be made private with az storage container set-permission"
        )
    if "Storage Blob Data Contributor" not in text:
        errors.append("bootstrap: deploy principal needs Storage Blob Data Contributor")
    if "Contributor" not in text:
        errors.append("bootstrap: deploy principal needs Contributor")
    if "User Access Administrator" not in text:
        errors.append("bootstrap: deploy principal needs User Access Administrator")
    if "gh variable set AZURE_CLIENT_ID" not in text:
        errors.append("bootstrap: gh variable set AZURE_CLIENT_ID is required")
    if "gh secret set POSTGRES_ADMIN_PASSWORD" not in text:
        errors.append("bootstrap: environment secret instructions are required")
    if "STATE_KEY" not in text:
        errors.append("bootstrap: state key must be configured")
    if "az ad app list --display-name" in text:
        errors.append(
            "bootstrap: do not select an Entra app by display name; use an explicit client ID or create one"
        )
    if "AZURE_CLIENT_ID" not in text:
        errors.append("bootstrap: explicit AZURE_CLIENT_ID reuse path is required")
    for var_name in (
        "API_HOSTNAME",
        "ACME_EMAIL",
        "ENABLE_EDGE_DIAGNOSTICS",
    ):
        if f'gh variable set {var_name} --body "${var_name}" --env "$GITHUB_ENVIRONMENT"' not in text:
            errors.append(
                f"bootstrap: must support setting {var_name} on GITHUB_ENVIRONMENT"
            )
    if 'gh secret set ALERT_WEBHOOK_URL --env "$GITHUB_ENVIRONMENT"' not in text:
        errors.append(
            "bootstrap: must support setting ALERT_WEBHOOK_URL as an environment secret on GITHUB_ENVIRONMENT"
        )
    return errors


def check_terraform_backend_text(text: str) -> List[str]:
    errors: List[str] = []
    if 'backend "azurerm"' not in text:
        errors.append("terraform: azurerm backend is required")
    if "use_azuread_auth = true" not in text:
        errors.append("terraform: backend must use Entra ID auth (use_azuread_auth)")
    if re.search(r"(?m)^\s*(access_key|shared_access_key)\s*=", text):
        errors.append("terraform: backend must not use a static storage key")
    return errors


def check_terraform_deploy_roles_text(text: str) -> List[str]:
    errors: List[str] = []
    for fragment in (
        'role_definition_name = "AcrPush"',
        'role_definition_name = "Azure Kubernetes Service RBAC Cluster Admin"',
        "var.deploy_principal_id",
    ):
        if fragment not in text:
            errors.append(f"terraform: deploy role wiring is missing {fragment}")
    if not re.search(r'principal_type\s*=\s*"ServicePrincipal"', text):
        errors.append(
            'terraform: deploy role wiring is missing principal_type = "ServicePrincipal"'
        )
    return errors


def check_terraform_outputs_text(text: str) -> List[str]:
    errors: List[str] = []
    for name in (
        "acr_name",
        "tenant_id",
        "namespace",
        "release_name",
        "postgres_admin_login",
    ):
        if f'output "{name}"' not in text:
            errors.append(f"terraform: output {name} is required by the workflow")
    return errors


def check_repo(repo: Path = REPO) -> List[str]:
    checks: List[tuple[Path, Callable[[str], List[str]]]] = [
        (WORKFLOW, check_workflow_text),
        (BOOTSTRAP, check_bootstrap_text),
        (VERSIONS, check_terraform_backend_text),
        (MAIN, check_terraform_deploy_roles_text),
        (OUTPUTS, check_terraform_outputs_text),
    ]
    errors: List[str] = []
    for required in (TARGET_CHECKER, PLAN_GUARD):
        if not (repo / required).is_file():
            errors.append(f"missing {required}")
    for relative, checker in checks:
        path = repo / relative
        if not path.exists():
            errors.append(f"missing {relative}")
            continue
        errors.extend(checker(path.read_text()))
    return errors


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repo",
        nargs="?",
        default=str(REPO),
        help="repository root",
    )
    args = parser.parse_args(argv)
    errors = check_repo(Path(args.repo))
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print("Deploy workflow checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
