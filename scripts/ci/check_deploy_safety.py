#!/usr/bin/env python3
"""Static deployment safety guardrails for ticket 34.

The checks run without Azure credentials. They require:
- a monthly Azure consumption budget alert with a real email recipient;
- a CanNotDelete lock on the application resource group;
- a CanNotDelete lock on the Terraform state resource group in the bootstrap;
- lifecycle prevent_destroy protections for data services and the lock;
- workflow wiring for budget inputs, post-deploy smoke and rollback checks.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[2]
MAIN = Path("infra/terraform/azure/main.tf")
VARIABLES = Path("infra/terraform/azure/variables.tf")
BOOTSTRAP = Path("scripts/ci/bootstrap_azure_oidc.sh")
WORKFLOW = Path(".github/workflows/deploy.yml")
ROLLBACK_SCRIPT = Path("scripts/ci/check_helm_rollback.py")
SMOKE_SCRIPT = Path("scripts/smoke.sh")

DATA_RESOURCES = (
    ("azurerm_servicebus_namespace", "main"),
    ("azurerm_servicebus_queue", "documents"),
    ("azurerm_storage_account", "main"),
    ("azurerm_storage_container", "documents"),
    ("azurerm_postgresql_flexible_server", "main"),
    ("azurerm_postgresql_flexible_server_database", "stratum"),
)

RESOURCE_RE = re.compile(r'(?m)^\s*resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
VARIABLE_RE = re.compile(r'(?m)^\s*variable\s+"([^"]+)"\s*\{')


def _brace_body(text: str, open_index: int) -> Optional[str]:
    """Return the body between matching braces, ignoring comments and strings."""
    depth = 0
    index = open_index
    length = len(text)
    while index < length:
        char = text[index]
        if char == '"':
            index += 1
            while index < length:
                if text[index] == "\\":
                    index += 2
                    continue
                if text[index] == '"':
                    break
                index += 1
            index += 1
            continue
        if char == "#" or (
            char == "/" and index + 1 < length and text[index + 1] == "/"
        ):
            newline = text.find("\n", index)
            if newline == -1:
                return None
            index = newline + 1
            continue
        if char == "/" and index + 1 < length and text[index + 1] == "*":
            end = text.find("*/", index + 2)
            if end == -1:
                return None
            index = end + 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_index + 1 : index]
        index += 1
    return None


def _blocks(text: str, pattern: re.Pattern[str]) -> Dict[str, str]:
    blocks: Dict[str, str] = {}
    for match in pattern.finditer(text):
        key = match.group(1) if match.lastindex == 1 else f"{match.group(1)}.{match.group(2)}"
        body = _brace_body(text, match.end() - 1)
        if body is not None:
            blocks[key] = body
    return blocks


def _resource_blocks(text: str) -> Dict[str, str]:
    return _blocks(text, RESOURCE_RE)


def _variable_blocks(text: str) -> Dict[str, str]:
    return _blocks(text, VARIABLE_RE)


def _child_blocks(body: str, keyword: str) -> List[str]:
    blocks: List[str] = []
    pattern = re.compile(rf"(?m)^\s*{re.escape(keyword)}\s*\{{")
    for match in pattern.finditer(body):
        child = _brace_body(body, match.end() - 1)
        if child is not None:
            blocks.append(child)
    return blocks


def _has_line(body: str, name: str, value_pattern: str) -> bool:
    return bool(
        re.search(
            rf"(?m)^\s*{re.escape(name)}\s*=\s*{value_pattern}\s*(?:#.*)?$",
            body,
        )
    )


def _has_prevent_destroy(body: str) -> bool:
    for lifecycle in _child_blocks(body, "lifecycle"):
        if _has_line(lifecycle, "prevent_destroy", r"true"):
            return True
    return False


def check_terraform_text(main_text: str, variables_text: str) -> List[str]:
    errors: List[str] = []
    resources = _resource_blocks(main_text)
    variables = _variable_blocks(variables_text)

    budget = resources.get("azurerm_consumption_budget_subscription.main")
    if budget is None:
        errors.append(
            "terraform: azurerm_consumption_budget_subscription.main budget alert is required"
        )
    else:
        if not _has_line(
            budget, "subscription_id", r'"/subscriptions/\$\{var\.subscription_id\}"'
        ):
            errors.append(
                'terraform: budget alert must use subscription_id = "/subscriptions/${var.subscription_id}"'
            )
        if not _has_line(budget, "amount", r"var\.monthly_budget_amount"):
            errors.append(
                "terraform: budget alert must use amount = var.monthly_budget_amount"
            )
        if not _has_line(budget, "time_grain", r'"Monthly"'):
            errors.append('terraform: budget alert must use time_grain = "Monthly"')
        if not re.search(
            r'(?m)^\s*start_date\s*=\s*formatdate\("YYYY-MM-01\x27T\x2700:00:00Z",\s*timestamp\(\)\)\s*$',
            budget,
        ):
            errors.append(
                "terraform: budget alert start_date must be the first day of the current month"
            )
        if not _has_line(budget, "ignore_changes", r"\[time_period\]"):
            errors.append(
                "terraform: budget alert needs lifecycle ignore_changes = [time_period]"
            )
        notifications = _child_blocks(budget, "notification")
        if not notifications:
            errors.append(
                "terraform: budget alert needs at least one notification block"
            )
        elif not any(
            _has_line(notification, "enabled", r"true")
            and _has_line(notification, "threshold", r"\d+(?:\.\d+)?")
            and _has_line(
                notification,
                "contact_emails",
                r"\[\s*var\.budget_alert_email\s*\]",
            )
            for notification in notifications
        ):
            errors.append(
                "terraform: budget alert notification must be enabled and use "
                "contact_emails = [var.budget_alert_email]"
            )

    email_variable = variables.get("budget_alert_email")
    if email_variable is None:
        errors.append(
            'terraform: variable "budget_alert_email" is required for budget alerts'
        )
    else:
        if not _has_line(email_variable, "type", r"string"):
            errors.append(
                'terraform: variable "budget_alert_email" must be a string'
            )
        if re.search(r"(?m)^\s*default\s*=", email_variable):
            errors.append(
                'terraform: variable "budget_alert_email" must not have a default; '
                "deployments need a real alert recipient"
            )

    amount_variable = variables.get("monthly_budget_amount")
    if amount_variable is None:
        errors.append(
            'terraform: variable "monthly_budget_amount" is required for budget alerts'
        )
    elif not _has_line(amount_variable, "type", r"number"):
        errors.append(
            'terraform: variable "monthly_budget_amount" must be a number'
        )

    lock = resources.get("azurerm_management_lock.resource_group")
    if lock is None:
        errors.append(
            "terraform: azurerm_management_lock.resource_group lock is required"
        )
    else:
        if not _has_line(lock, "scope", r"azurerm_resource_group\.main\.id"):
            errors.append(
                "terraform: resource group lock must use scope = azurerm_resource_group.main.id"
            )
        if not _has_line(lock, "lock_level", r'"CanNotDelete"'):
            errors.append(
                'terraform: resource group lock must use lock_level = "CanNotDelete"'
            )
        if not _has_prevent_destroy(lock):
            errors.append(
                "terraform: resource group lock must set lifecycle prevent_destroy = true"
            )

    for resource_type, name in DATA_RESOURCES:
        key = f"{resource_type}.{name}"
        block = resources.get(key)
        if block is None:
            errors.append(f"terraform: resource {key} is required for destroy protection")
        elif not _has_prevent_destroy(block):
            errors.append(
                f"terraform: {key} must set lifecycle prevent_destroy = true"
            )

    return errors


def check_bootstrap_text(text: str) -> List[str]:
    errors: List[str] = []
    if not re.search(r"(?m)^\s*require\s+BUDGET_ALERT_EMAIL\s*$", text):
        errors.append("bootstrap: BUDGET_ALERT_EMAIL must be required")
    if "gh variable set BUDGET_ALERT_EMAIL" not in text:
        errors.append(
            "bootstrap: BUDGET_ALERT_EMAIL must be set with gh variable set"
        )
    if "gh variable set MONTHLY_BUDGET_AMOUNT" not in text:
        errors.append(
            "bootstrap: MONTHLY_BUDGET_AMOUNT must be set with gh variable set"
        )

    blob_update = re.search(
        r"az storage account blob-service-properties update"
        r"(?:(?!az storage account blob-service-properties update).)*",
        text,
        re.S,
    )
    if blob_update is None:
        errors.append(
            "bootstrap: state account blob versioning and delete retention are required"
        )
    else:
        command = blob_update.group(0)
        if "--enable-versioning true" not in command:
            errors.append(
                "bootstrap: state account must use --enable-versioning true"
            )
        if "--enable-delete-retention true" not in command:
            errors.append(
                "bootstrap: state account must use --enable-delete-retention true"
            )
        if "--delete-retention-days 30" not in command:
            errors.append(
                "bootstrap: state account must keep 30 days of blob delete retention"
            )

    lock_create = re.search(r"az lock create(?:(?!az lock create).)*", text, re.S)
    if lock_create is None:
        errors.append(
            "bootstrap: state resource group lock requires az lock create"
        )
    else:
        command = lock_create.group(0)
        if "--lock-type CanNotDelete" not in command:
            errors.append(
                "bootstrap: state resource group lock must use --lock-type CanNotDelete"
            )
        if '--resource-group "$STATE_RESOURCE_GROUP"' not in command:
            errors.append(
                'bootstrap: state resource group lock must target --resource-group "$STATE_RESOURCE_GROUP"'
            )
    if "az lock show" not in text:
        errors.append(
            "bootstrap: state resource group lock check must use az lock show before creating the lock"
        )
    if re.search(r"(?m)^\s*az lock delete\b", text):
        errors.append(
            "bootstrap: az lock delete is not allowed; the state lock is a guardrail"
        )
    return errors


def check_workflow_text(text: str) -> List[str]:
    errors: List[str] = []

    budget_env = (
        r"(?m)^      BUDGET_ALERT_EMAIL:\s*\$\{\{\s*vars\.BUDGET_ALERT_EMAIL\s*\}\}\s*$"
    )
    if not re.search(budget_env, text):
        errors.append(
            "workflow: BUDGET_ALERT_EMAIL must come from vars.BUDGET_ALERT_EMAIL"
        )
    if not re.search(
        r"(?m)^      TF_VAR_budget_alert_email:\s*\$\{\{\s*vars\.BUDGET_ALERT_EMAIL\s*\}\}\s*$",
        text,
    ):
        errors.append(
            "workflow: TF_VAR_budget_alert_email must come from vars.BUDGET_ALERT_EMAIL"
        )
    if not re.search(
        r"(?m)^      TF_VAR_monthly_budget_amount:\s*\$\{\{\s*vars\.MONTHLY_BUDGET_AMOUNT\s*\|\|\s*'100'\s*\}\}\s*$",
        text,
    ):
        errors.append(
            "workflow: TF_VAR_monthly_budget_amount must come from vars.MONTHLY_BUDGET_AMOUNT with default 100"
        )

    preflight = re.search(
        r"(?ms)^      - name: Check required configuration\s*$.*?(?=^      - name: |\Z)",
        text,
    )
    if preflight is None:
        errors.append("workflow: Check required configuration preflight step is required")
    elif "BUDGET_ALERT_EMAIL" not in preflight.group(0):
        errors.append("workflow: preflight must require BUDGET_ALERT_EMAIL")

    app_install = re.search(
        r'helm upgrade --install[^\n]*\$RELEASE_NAME[^\n]*infra/helm/stratum',
        text,
    )
    if app_install is None:
        errors.append("workflow: app chart deploy step is required")
        app_install_start = -1
    else:
        app_install_start = app_install.start()

    rollback_step = re.search(
        r"(?ms)^      - name: Check rollback path\s*$.*?(?=^      - name: |\Z)",
        text,
    )
    if rollback_step is None:
        errors.append("workflow: Check rollback path step is required")
        rollback_start = -1
    else:
        rollback_start = rollback_step.start()
        step = rollback_step.group(0)
        for fragment in (
            'helm history "$RELEASE_NAME" -n "$NAMESPACE" -o json',
            "helm history stratum-observability -n observability -o json",
            "scripts/ci/check_helm_rollback.py",
            '--app-history "$RUNNER_TEMP/stratum-app-history.json"',
            '--observability-history "$RUNNER_TEMP/stratum-observability-history.json"',
            '--release "$RELEASE_NAME"',
            '--namespace "$NAMESPACE"',
            "--observability-release stratum-observability",
            "--observability-namespace observability",
            'helm get manifest "$RELEASE_NAME" -n "$NAMESPACE" --revision "$APP_ROLLBACK_REVISION"',
            "helm get manifest stratum-observability -n observability --revision \"$OBSERVABILITY_ROLLBACK_REVISION\"",
            'echo "APP_ROLLBACK_REVISION=$APP_ROLLBACK_REVISION" >> "$GITHUB_ENV"',
            'echo "APP_ROLLBACK_REVISION=uninstall" >> "$GITHUB_ENV"',
            "GITHUB_STEP_SUMMARY",
        ):
            if fragment not in step:
                errors.append(
                    f"workflow: Check rollback path is missing {fragment}"
                )
        if app_install_start != -1 and rollback_step.start() < app_install_start:
            errors.append(
                "workflow: Check rollback path must run after the app chart deploy"
            )

    smoke_step = re.search(
        r"(?ms)^      - name: Post-deploy smoke\s*$.*?(?=^      - name: |\Z)",
        text,
    )
    if smoke_step is None:
        errors.append("workflow: Post-deploy smoke step is required")
        smoke_start = -1
    else:
        smoke_start = smoke_step.start()
        step = smoke_step.group(0)
        for fragment in (
            "id: smoke",
            'kubectl -n "$NAMESPACE" port-forward "svc/${RELEASE_NAME}-stratum-api" 18080:8080',
            "kubectl -n observability port-forward svc/jaeger 16686:16686",
            "trap 'kill \"$API_PID\" \"$JAEGER_PID\" 2>/dev/null || true' EXIT",
            "API_URL=http://127.0.0.1:18080",
            "JAEGER_URL=http://127.0.0.1:16686",
            'API_KEY="$API_KEY"',
            "bash scripts/smoke.sh",
            "secrets.SEED_API_KEY",
        ):
            if fragment not in step:
                errors.append(
                    f"workflow: Post-deploy smoke is missing {fragment}"
                )
        if app_install_start != -1 and smoke_step.start() < app_install_start:
            errors.append(
                "workflow: Post-deploy smoke must run after the app chart deploy"
            )
        if rollback_start != -1 and smoke_step.start() < rollback_start:
            errors.append(
                "workflow: Post-deploy smoke must run after the rollback path check"
            )

    failure_step = re.search(
        r"(?ms)^      - name: Roll back on smoke failure\s*$.*?(?=^      - name: |\Z)",
        text,
    )
    if failure_step is None:
        errors.append("workflow: Roll back on smoke failure step is required")
    else:
        step = failure_step.group(0)
        if not re.search(
            r"(?m)^        if:\s*failure\(\)\s*&&\s*steps\.smoke\.outcome\s*==\s*'failure'\s*$",
            step,
        ):
            errors.append(
                "workflow: Roll back on smoke failure must run only when the smoke step fails"
            )
        for fragment in (
            'if [ -z "${APP_ROLLBACK_REVISION:-}" ]',
            'if [[ "$APP_ROLLBACK_REVISION" =~ ^[0-9]+$ ]]',
            'helm rollback "$RELEASE_NAME" "$APP_ROLLBACK_REVISION" -n "$NAMESPACE" --wait --timeout 10m',
            'helm status "$RELEASE_NAME" -n "$NAMESPACE"',
            'helm uninstall "$RELEASE_NAME" -n "$NAMESPACE" --wait --timeout 10m',
            'kubectl -n "$NAMESPACE" rollout status "deployment/${RELEASE_NAME}-stratum-api" --timeout=5m',
            'kubectl -n "$NAMESPACE" rollout status "deployment/${RELEASE_NAME}-stratum-relay" --timeout=5m',
            "exit 1",
        ):
            if fragment not in step:
                errors.append(
                    f"workflow: Roll back on smoke failure is missing {fragment}"
                )
        if smoke_start != -1 and failure_step.start() < smoke_start:
            errors.append(
                "workflow: Roll back on smoke failure must run after Post-deploy smoke"
            )

    return errors


def check_repo(repo: Path = REPO) -> List[str]:
    errors: List[str] = []
    paths = {
        "main": repo / MAIN,
        "variables": repo / VARIABLES,
        "bootstrap": repo / BOOTSTRAP,
        "workflow": repo / WORKFLOW,
        "rollback": repo / ROLLBACK_SCRIPT,
        "smoke": repo / SMOKE_SCRIPT,
    }
    for label, path in paths.items():
        if not path.is_file():
            errors.append(f"missing {path.relative_to(repo)} ({label})")
    if not errors:
        errors.extend(
            check_terraform_text(
                paths["main"].read_text(),
                paths["variables"].read_text(),
            )
        )
        errors.extend(check_bootstrap_text(paths["bootstrap"].read_text()))
        errors.extend(check_workflow_text(paths["workflow"].read_text()))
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
    print("Deployment safety checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
