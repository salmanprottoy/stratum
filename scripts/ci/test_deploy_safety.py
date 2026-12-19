import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Optional, Tuple

import check_deploy_safety

REPO = Path(__file__).resolve().parents[2]
MAIN = REPO / "infra/terraform/azure/main.tf"
VARIABLES = REPO / "infra/terraform/azure/variables.tf"
WORKFLOW = REPO / ".github/workflows/deploy.yml"
BOOTSTRAP = REPO / "scripts/ci/bootstrap_azure_oidc.sh"
SMOKE = REPO / "scripts/smoke.sh"

DATA_RESOURCES = (
    ("azurerm_servicebus_namespace", "main"),
    ("azurerm_servicebus_queue", "documents"),
    ("azurerm_storage_account", "main"),
    ("azurerm_storage_container", "documents"),
    ("azurerm_postgresql_flexible_server", "main"),
    ("azurerm_postgresql_flexible_server_database", "stratum"),
)


def read(path: Path) -> str:
    return path.read_text()


def remove_lifecycle(text: str, resource_type: str, name: str) -> str:
    marker = f'resource "{resource_type}" "{name}"'
    start = text.index(marker)
    lifecycle_start = text.index("lifecycle {", start)
    lifecycle_end = text.index("}", lifecycle_start) + 1
    mutated = text[:lifecycle_start] + "# lifecycle removed" + text[lifecycle_end:]
    if mutated == text:
        raise AssertionError(f"lifecycle not found for {marker}")
    return mutated


def remove_notification(text: str, index: int) -> str:
    marker = "  notification {"
    starts = []
    position = 0
    while True:
        found = text.find(marker, position)
        if found == -1:
            break
        starts.append(found)
        position = found + len(marker)
    start = starts[index]
    end = text.index("\n  }\n", start) + len("\n  }\n")
    return text[:start] + text[end:]


class TerraformSafetyTest(unittest.TestCase):
    def test_current_terraform_passes(self) -> None:
        self.assertEqual(
            [],
            check_deploy_safety.check_terraform_text(read(MAIN), read(VARIABLES)),
        )

    def test_budget_alert_resource_is_required(self) -> None:
        text = read(MAIN).replace(
            'resource "azurerm_consumption_budget_subscription" "main"',
            'resource "azurerm_consumption_budget_subscription" "other"',
            1,
        )
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("budget" in error.lower() for error in errors), errors)

    def test_budget_alert_uses_subscription_resource_id(self) -> None:
        text = read(MAIN).replace(
            'subscription_id = "/subscriptions/${var.subscription_id}"',
            "subscription_id = var.subscription_id",
            1,
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("subscriptions" in error for error in errors), errors)

    def test_budget_alert_needs_the_configured_email_recipient(self) -> None:
        text = read(MAIN).replace(
            "contact_emails = [var.budget_alert_email]",
            "contact_emails = []",
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("budget_alert_email" in error for error in errors), errors)

    def test_budget_alert_requires_all_three_notifications(self) -> None:
        original = read(MAIN)
        for index in range(3):
            with self.subTest(index=index):
                mutated = remove_notification(original, index)
                errors = check_deploy_safety.check_terraform_text(
                    mutated, read(VARIABLES)
                )
                self.assertTrue(
                    any(
                        "notification" in error.lower()
                        and "three" in error.lower()
                        for error in errors
                    ),
                    errors,
                )

    def test_budget_alert_requires_each_threshold_and_type(self) -> None:
        original = read(MAIN)
        mutations = (
            (
                "threshold      = 80\n    operator       = \"GreaterThan\"\n    threshold_type = \"Actual\"",
                "threshold      = 75\n    operator       = \"GreaterThan\"\n    threshold_type = \"Actual\"",
                ("80", "Actual"),
            ),
            (
                "threshold      = 100\n    operator       = \"GreaterThan\"\n    threshold_type = \"Forecasted\"",
                "threshold      = 100\n    operator       = \"GreaterThan\"\n    threshold_type = \"Actual\"",
                ("100", "Forecasted"),
            ),
            (
                "threshold      = 100\n    operator       = \"GreaterThan\"\n    threshold_type = \"Actual\"",
                "threshold      = 90\n    operator       = \"GreaterThan\"\n    threshold_type = \"Actual\"",
                ("100", "Actual"),
            ),
        )
        for old, new, expected in mutations:
            with self.subTest(expected=expected):
                self.assertIn(old, original)
                mutated = original.replace(old, new, 1)
                errors = check_deploy_safety.check_terraform_text(
                    mutated, read(VARIABLES)
                )
                self.assertTrue(
                    any(
                        expected[0] in error and expected[1] in error
                        for error in errors
                    ),
                    errors,
                )

    def test_budget_alert_checks_each_recipient(self) -> None:
        text = read(MAIN).replace(
            "contact_emails = [var.budget_alert_email]",
            "contact_emails = [var.other_email]",
            1,
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(
            any("budget_alert_email" in error for error in errors), errors
        )

    def test_budget_alert_email_variable_cannot_have_a_default(self) -> None:
        text = read(VARIABLES)
        start = text.index('variable "budget_alert_email"')
        opening = text.index("{", start) + 1
        mutated = (
            text[:opening]
            + '\n  default = "ops@example.com"'
            + text[opening:]
        )
        errors = check_deploy_safety.check_terraform_text(read(MAIN), mutated)
        self.assertTrue(any("default" in error.lower() for error in errors), errors)

    def test_budget_alert_ignores_monthly_start_date_drift(self) -> None:
        text = read(MAIN).replace(
            "ignore_changes = [time_period]",
            "ignore_changes = []",
            1,
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("ignore_changes" in error for error in errors), errors)

    def test_resource_group_lock_is_required(self) -> None:
        text = read(MAIN).replace(
            'lock_level = "CanNotDelete"',
            'lock_level = "ReadOnly"',
            1,
        )
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("CanNotDelete" in error for error in errors), errors)

    def test_resource_group_lock_is_protected_from_destroy(self) -> None:
        text = remove_lifecycle(read(MAIN), "azurerm_management_lock", "resource_group")
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(
            any("prevent_destroy" in error and "lock" in error.lower() for error in errors),
            errors,
        )

    def test_data_services_prevent_destroy(self) -> None:
        for resource_type, name in DATA_RESOURCES:
            with self.subTest(resource=f"{resource_type}.{name}"):
                text = remove_lifecycle(read(MAIN), resource_type, name)
                errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
                self.assertTrue(
                    any(
                        resource_type in error
                        and name in error
                        and "prevent_destroy" in error
                        for error in errors
                    ),
                    errors,
                )

    def test_commented_prevent_destroy_does_not_count(self) -> None:
        text = read(MAIN)
        start = text.index('resource "azurerm_storage_account" "main"')
        value = text.index("prevent_destroy = true", start)
        mutated = text[:value] + "# " + text[value:]
        errors = check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        self.assertTrue(
            any("azurerm_storage_account" in error and "prevent_destroy" in error for error in errors),
            errors,
        )


    def test_slash_comment_prevent_destroy_does_not_count(self) -> None:
        text = read(MAIN)
        start = text.index('resource "azurerm_storage_account" "main"')
        value = text.index("prevent_destroy = true", start)
        mutated = text[:value] + "// " + text[value:]
        errors = check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        self.assertTrue(
            any(
                "azurerm_storage_account" in error
                and "prevent_destroy" in error
                for error in errors
            ),
            errors,
        )

    def test_hcl_comment_stripper_preserves_quoted_markers(self) -> None:
        text = 'notes = "keep // and # inside"\n// drop me\n# drop me too\n'
        stripped = check_deploy_safety._strip_hcl_comments(text)
        self.assertIn('"keep // and # inside"', stripped)
        self.assertNotIn("drop me", stripped)

    def test_block_commented_prevent_destroy_does_not_count(self) -> None:
        text = read(MAIN)
        start = text.index('resource "azurerm_storage_account" "main"')
        lifecycle_start = text.index("lifecycle {", start)
        lifecycle_end = text.index("}", lifecycle_start) + 1
        mutated = (
            text[:lifecycle_start]
            + "/* "
            + text[lifecycle_start:lifecycle_end]
            + " */"
            + text[lifecycle_end:]
        )
        errors = check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        self.assertTrue(
            any(
                "azurerm_storage_account" in error
                and "prevent_destroy" in error
                for error in errors
            ),
            errors,
        )


class BootstrapSafetyTest(unittest.TestCase):
    def test_current_bootstrap_passes(self) -> None:
        self.assertEqual([], check_deploy_safety.check_bootstrap_text(read(BOOTSTRAP)))

    def test_bootstrap_requires_budget_alert_email(self) -> None:
        text = read(BOOTSTRAP).replace("require BUDGET_ALERT_EMAIL", ":")
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("BUDGET_ALERT_EMAIL" in error for error in errors), errors
        )

    def test_bootstrap_sets_budget_and_cost_variables(self) -> None:
        text = read(BOOTSTRAP).replace(
            "gh variable set BUDGET_ALERT_EMAIL",
            "gh variable set OTHER",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("BUDGET_ALERT_EMAIL" in error for error in errors), errors
        )

        text = read(BOOTSTRAP).replace(
            "gh variable set MONTHLY_BUDGET_AMOUNT",
            "gh variable set OTHER",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("MONTHLY_BUDGET_AMOUNT" in error for error in errors), errors
        )

    def test_bootstrap_locks_the_state_resource_group(self) -> None:
        text = read(BOOTSTRAP).replace("az lock create", "az group show")
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("lock" in error.lower() and "state" in error.lower() for error in errors),
            errors,
        )

    def test_bootstrap_state_lock_is_can_not_delete(self) -> None:
        text = read(BOOTSTRAP).replace(
            "--lock-type CanNotDelete",
            "--lock-type ReadOnly",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("CanNotDelete" in error for error in errors), errors)

    def test_bootstrap_checks_existing_state_lock(self) -> None:
        text = read(BOOTSTRAP).replace("az lock list", "az lock show")
        self.assertNotEqual(text, read(BOOTSTRAP))
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("az lock list" in error for error in errors), errors)

    def test_bootstrap_lock_lookup_fails_closed(self) -> None:
        text = read(BOOTSTRAP).replace(
            'if ! EXISTING_STATE_LOCK_LEVEL="$(az lock list',
            'EXISTING_STATE_LOCK_LEVEL="$(az lock list',
            1,
        )
        self.assertNotEqual(text, read(BOOTSTRAP))
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("fail closed" in error for error in errors), errors)

    def test_bootstrap_group_lookup_fails_closed(self) -> None:
        text = read(BOOTSTRAP).replace(
            'if ! STATE_GROUP_ID="$(az group show',
            'STATE_GROUP_ID="$(az group show',
            1,
        )
        self.assertNotEqual(text, read(BOOTSTRAP))
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("az group show" in error for error in errors), errors)

    def test_bootstrap_lock_lookup_matches_the_resource_group_lock_id(self) -> None:
        text = read(BOOTSTRAP).replace(
            "--query \"[?id=='${STATE_LOCK_ID}'].level | [0]\"",
            "--query \"[?name=='${STATE_LOCK_NAME}'].level | [0]\"",
            1,
        )
        self.assertNotEqual(text, read(BOOTSTRAP))
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("state lock id" in error.lower() for error in errors), errors
        )

    def test_bootstrap_protects_state_blob_history(self) -> None:
        text = read(BOOTSTRAP).replace(
            "az storage account blob-service-properties update",
            "az storage account show",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any(
                "blob" in error.lower() and "versioning" in error.lower()
                for error in errors
            ),
            errors,
        )

        text = read(BOOTSTRAP).replace(
            "--enable-versioning true",
            "--enable-versioning false",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("--enable-versioning" in error for error in errors), errors)

        text = read(BOOTSTRAP).replace(
            "--enable-delete-retention true",
            "--enable-delete-retention false",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("--enable-delete-retention" in error for error in errors), errors
        )

    def test_bootstrap_never_deletes_the_state_lock(self) -> None:
        text = read(BOOTSTRAP) + "\naz lock delete --name stratum-state-protect --resource-group \"$STATE_RESOURCE_GROUP\"\n"
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("lock delete" in error for error in errors), errors)


class BootstrapExecutionTest(unittest.TestCase):
    def run_bootstrap(
        self,
        lock_level: Optional[str] = None,
        lock_error: bool = False,
        group_id: Optional[str] = None,
        group_error: bool = False,
        child_lock: bool = False,
        with_gh: bool = True,
    ) -> Tuple[subprocess.CompletedProcess, str, str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            az_log = tmp_path / "az.log"
            gh_log = tmp_path / "gh.log"
            az_script = bin_dir / "az"
            az_script.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$FAKE_AZ_LOG"
case "$*" in
  "account set"*) exit 0 ;;
  "account show"*) echo tenant-123 ;;
  "group create"*) exit 0 ;;
  "group show"*)
    if [ -n "${FAKE_GROUP_ERROR:-}" ]; then echo "group lookup failed" >&2; exit 1; fi
    echo "${FAKE_GROUP_ID:-/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/stratum-tfstate}"
    exit 0 ;;
  "storage account"*) exit 0 ;;
  "storage container"*) exit 0 ;;
  "lock list"*)
    if [ -n "${FAKE_LOCK_ERROR:-}" ]; then echo "lookup failed" >&2; exit 1; fi
    expected="id=='${FAKE_GROUP_ID:-/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/stratum-tfstate}/providers/Microsoft.Authorization/locks/stratum-state-protect'"
    case "$*" in
      *"$expected"*)
        if [ -n "${FAKE_LOCK_LEVEL:-}" ]; then echo "$FAKE_LOCK_LEVEL"; fi
        exit 0 ;;
      *"name=='stratum-state-protect'"*)
        if [ -n "${FAKE_CHILD_LOCK:-}" ]; then echo CanNotDelete; fi
        exit 0 ;;
    esac
    exit 0 ;;
  "lock show"*)
    if [ -n "${FAKE_LOCK_LEVEL:-}" ]; then echo "$FAKE_LOCK_LEVEL"; exit 0; fi
    exit 1 ;;
  "lock "*) exit 0 ;;
  "ad app show"*) echo app-object-id ;;
  "ad app federated-credential"*) echo "repo:salmanprottoy/stratum:environment:aks" ;;
  "ad app "*) exit 0 ;;
  "ad sp "*)
    case "$*" in *"--query id"*) echo sp-object-id ;; esac
    exit 0 ;;
  "role assignment "*) echo role-id ;;
  *) echo "unexpected az: $*" >&2; exit 1 ;;
esac
"""
            )
            az_script.chmod(0o755)
            if with_gh:
                gh_script = bin_dir / "gh"
                gh_script.write_text(
                    """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
exit 0
"""
                )
                gh_script.chmod(0o755)
            else:
                for name in ("bash", "cat", "mktemp", "rm"):
                    executable = shutil.which(name)
                    if executable is None:
                        raise AssertionError(f"required test command not found: {name}")
                    (bin_dir / name).symlink_to(executable)
            env = os.environ.copy()
            env.pop("FAKE_LOCK_LEVEL", None)
            env.pop("FAKE_LOCK_ERROR", None)
            env.pop("FAKE_GROUP_ID", None)
            env.pop("FAKE_GROUP_ERROR", None)
            env.pop("FAKE_CHILD_LOCK", None)
            env.pop("GITHUB_ENVIRONMENT", None)
            env.pop("DEPLOY_SCOPE", None)
            path = f"{bin_dir}:{os.environ['PATH']}" if with_gh else str(bin_dir)
            if not with_gh and shutil.which("gh", path=path) is not None:
                raise AssertionError("missing-gh fixture must not resolve a real gh")
            env.update(
                {
                    "PATH": path,
                    "FAKE_AZ_LOG": str(az_log),
                    "FAKE_GH_LOG": str(gh_log),
                    "SUBSCRIPTION_ID": "00000000-0000-0000-0000-000000000000",
                    "GITHUB_REPOSITORY": "salmanprottoy/stratum",
                    "GITHUB_ENVIRONMENT": "aks",
                    "DEPLOY_SCOPE": "",
                    "STATE_STORAGE_ACCOUNT": "stratumtfstate1234",
                    "STATE_RESOURCE_GROUP": "stratum-tfstate",
                    "STATE_LOCK_NAME": "stratum-state-protect",
                    "STATE_CONTAINER": "tfstate",
                    "STATE_KEY": "stratum/azure.tfstate",
                    "BUDGET_ALERT_EMAIL": "ops@example.com",
                    "MONTHLY_BUDGET_AMOUNT": "100",
                    "AZURE_CLIENT_ID": "00000000-0000-0000-0000-000000000001",
                }
            )
            if lock_level is not None:
                env["FAKE_LOCK_LEVEL"] = lock_level
            if lock_error:
                env["FAKE_LOCK_ERROR"] = "1"
            if group_id is not None:
                env["FAKE_GROUP_ID"] = group_id
            if group_error:
                env["FAKE_GROUP_ERROR"] = "1"
            if child_lock:
                env["FAKE_CHILD_LOCK"] = "1"
            result = subprocess.run(
                ["bash", str(BOOTSTRAP)],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
            az_output = az_log.read_text() if az_log.exists() else ""
            gh_output = gh_log.read_text() if gh_log.exists() else ""
            return result, az_output, gh_output

    def test_bootstrap_creates_missing_state_lock_and_blob_protection(self) -> None:
        result, az_log, gh_log = self.run_bootstrap()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("lock create --name stratum-state-protect", az_log)
        self.assertIn("--lock-type CanNotDelete", az_log)
        self.assertIn("storage account blob-service-properties update", az_log)
        self.assertIn("--enable-versioning true", az_log)
        self.assertIn("--enable-delete-retention true", az_log)
        self.assertNotIn("lock delete", az_log)
        self.assertIn("variable set BUDGET_ALERT_EMAIL", gh_log)

    def test_bootstrap_reuses_existing_can_not_delete_lock(self) -> None:
        result, az_log, _ = self.run_bootstrap(lock_level="CanNotDelete")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("lock create", az_log)

    def test_bootstrap_rejects_weaker_existing_state_lock(self) -> None:
        result, az_log, _ = self.run_bootstrap(lock_level="ReadOnly")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("expected CanNotDelete", result.stderr)
        self.assertNotIn("lock create", az_log)

    def test_bootstrap_fails_when_state_lock_lookup_fails(self) -> None:
        result, az_log, _ = self.run_bootstrap(lock_error=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("failed to read existing state resource group locks", result.stderr)
        self.assertNotIn("lock create", az_log)

    def test_bootstrap_fails_when_group_lookup_fails(self) -> None:
        result, az_log, _ = self.run_bootstrap(group_error=True)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("failed to resolve state resource group ID", result.stderr)
        self.assertNotIn("lock create", az_log)

    def test_bootstrap_uses_canonical_group_id_for_lock_lookup(self) -> None:
        canonical = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/STRATUM-TFSTATE"
        result, az_log, _ = self.run_bootstrap(
            lock_level="CanNotDelete", group_id=canonical
        )
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("lock list", az_log)
        self.assertNotIn("lock create", az_log)

    def test_bootstrap_ignores_same_name_child_lock(self) -> None:
        result, az_log, _ = self.run_bootstrap(child_lock=True)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("lock create --name stratum-state-protect", az_log)

    def test_bootstrap_does_not_claim_variables_when_gh_is_missing(self) -> None:
        result, _, _ = self.run_bootstrap(with_gh=False)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Set BUDGET_ALERT_EMAIL and MONTHLY_BUDGET_AMOUNT", result.stdout)
        self.assertNotIn("The bootstrap set BUDGET_ALERT_EMAIL", result.stdout)


class SmokeSafetyTest(unittest.TestCase):
    def test_current_smoke_passes(self) -> None:
        self.assertEqual([], check_deploy_safety.check_smoke_text(read(SMOKE)))

    def test_smoke_curl_calls_have_timeouts(self) -> None:
        text = read(SMOKE).replace("--max-time 5 ", "", 1)
        self.assertNotEqual(text, read(SMOKE))
        errors = check_deploy_safety.check_smoke_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_smoke_zero_timeout_is_rejected(self) -> None:
        for value in ("0", "0.0", "5s"):
            with self.subTest(value=value):
                text = read(SMOKE).replace("--max-time 5", f"--max-time {value}", 1)
                self.assertNotEqual(text, read(SMOKE))
                errors = check_deploy_safety.check_smoke_text(text)
                self.assertTrue(any("--max-time" in error for error in errors), errors)


class WorkflowSafetyTest(unittest.TestCase):
    def test_current_workflow_passes(self) -> None:
        self.assertEqual([], check_deploy_safety.check_workflow_text(read(WORKFLOW)))

    def test_workflow_passes_budget_inputs_to_terraform(self) -> None:
        text = read(WORKFLOW).replace(
            "TF_VAR_budget_alert_email: ${{ vars.BUDGET_ALERT_EMAIL }}",
            'TF_VAR_budget_alert_email: ""',
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("TF_VAR_budget_alert_email" in error for error in errors), errors
        )

        text = read(WORKFLOW).replace(
            "TF_VAR_monthly_budget_amount: ${{ vars.MONTHLY_BUDGET_AMOUNT || '100' }}",
            "TF_VAR_monthly_budget_amount: ''",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("TF_VAR_monthly_budget_amount" in error for error in errors), errors
        )

    def test_workflow_preflight_requires_budget_alert_email(self) -> None:
        text = read(WORKFLOW).replace(
            "            BUDGET_ALERT_EMAIL \\\n",
            "",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any(
                "BUDGET_ALERT_EMAIL" in error and "preflight" in error.lower()
                for error in errors
            ),
            errors,
        )

    def test_workflow_preflight_rejects_external_otel_endpoint(self) -> None:
        guard = (
            '          if [ -n "${OTEL_ENDPOINT:-}" ] && '
            '[ "$OTEL_ENDPOINT" != "http://otel-collector.observability.svc.cluster.local:4317" ]; then\n'
        )
        self.assertIn(guard, read(WORKFLOW))
        text = read(WORKFLOW).replace(guard, "", 1)
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any(
                "OTEL_ENDPOINT" in error and "preflight" in error.lower()
                for error in errors
            ),
            errors,
        )

    def test_required_checks_cannot_be_disabled_by_condition(self) -> None:
        mutations = (
            (
                "        id: smoke\n",
                "        id: smoke\n        if: false\n",
                "Post-deploy smoke",
            ),
            (
                "      - name: Check rollback path\n",
                "      - name: Check rollback path\n        if: false\n",
                "Check rollback path",
            ),
        )
        for old, new, step_name in mutations:
            with self.subTest(step=step_name):
                self.assertIn(old, read(WORKFLOW))
                text = read(WORKFLOW).replace(old, new, 1)
                errors = check_deploy_safety.check_workflow_text(text)
                self.assertTrue(
                    any(
                        step_name in error and "condition" in error.lower()
                        for error in errors
                    ),
                    errors,
                )

    def test_required_checks_cannot_ignore_errors(self) -> None:
        for value in ("True", "${{ true }}"):
            with self.subTest(value=value):
                old = "        id: smoke\n"
                self.assertIn(old, read(WORKFLOW))
                text = read(WORKFLOW).replace(
                    old,
                    old + f"        continue-on-error: {value}\n",
                    1,
                )
                errors = check_deploy_safety.check_workflow_text(text)
                self.assertTrue(
                    any(
                        "Post-deploy smoke" in error
                        and "continue-on-error" in error
                        for error in errors
                    ),
                    errors,
                )

    def test_workflow_curl_calls_have_timeouts(self) -> None:
        text = read(WORKFLOW).replace(
            "curl -fsS --max-time 5 http://127.0.0.1:18080/readyz",
            "curl -fsS http://127.0.0.1:18080/readyz",
            1,
        )
        self.assertNotEqual(text, read(WORKFLOW))
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_workflow_zero_timeout_is_rejected(self) -> None:
        text = read(WORKFLOW).replace("--max-time 5", "--max-time 0", 1)
        self.assertNotEqual(text, read(WORKFLOW))
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_workflow_removes_runner_secret_files(self) -> None:
        text = read(WORKFLOW).replace(
            'rm -f \\\n            "$RUNNER_TEMP/stratum-aks-values.json" \\\n',
            "true\n",
            1,
        )
        self.assertNotEqual(text, read(WORKFLOW))
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("runner" in error.lower() or "clean" in error.lower() for error in errors), errors)

    def test_workflow_cleanup_runs_after_rollback(self) -> None:
        text = read(WORKFLOW)
        cleanup_start = text.index("      - name: Clean up runner secret files")
        cleanup = text[cleanup_start:].rstrip() + "\n"
        without_cleanup = text[:cleanup_start].rstrip() + "\n"
        rollback_start = without_cleanup.index("      - name: Roll back on smoke failure")
        mutated = (
            without_cleanup[:rollback_start]
            + cleanup
            + "\n"
            + without_cleanup[rollback_start:]
        )
        errors = check_deploy_safety.check_workflow_text(mutated)
        self.assertTrue(
            any(
                "Clean up runner secret files" in error
                and "Roll back" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_has_post_deploy_smoke(self) -> None:
        text = read(WORKFLOW).replace(
            "      - name: Post-deploy smoke\n",
            "      - name: Other smoke\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("Post-deploy smoke" in error for error in errors), errors
        )

    def test_post_deploy_smoke_has_an_id(self) -> None:
        text = read(WORKFLOW).replace("        id: smoke\n", "")
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("id: smoke" in error for error in errors), errors)

    def test_workflow_exports_the_rollback_target(self) -> None:
        text = read(WORKFLOW).replace(
            'echo "APP_ROLLBACK_REVISION=uninstall" >> "$GITHUB_ENV"',
            "true",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("GITHUB_ENV" in error or "APP_ROLLBACK_REVISION" in error for error in errors),
            errors,
        )

    def test_workflow_has_rollback_on_smoke_failure(self) -> None:
        text = read(WORKFLOW).replace(
            "      - name: Roll back on smoke failure\n",
            "      - name: Other failure step\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("Roll back on smoke failure" in error for error in errors), errors
        )

    def test_rollback_on_smoke_failure_is_gated_to_smoke(self) -> None:
        text = read(WORKFLOW).replace(
            "        if: failure() && steps.smoke.outcome == 'failure'\n",
            "        if: always()\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any(
                "smoke" in error.lower() and "fail" in error.lower()
                for error in errors
            ),
            errors,
        )

    def test_rollback_on_smoke_failure_uses_verified_target_or_uninstall(self) -> None:
        text = read(WORKFLOW).replace(
            'helm rollback "$RELEASE_NAME" "$APP_ROLLBACK_REVISION" -n "$NAMESPACE" --wait --timeout 10m',
            'helm rollback "$RELEASE_NAME" 0 -n "$NAMESPACE"',
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("APP_ROLLBACK_REVISION" in error for error in errors), errors
        )

        text = read(WORKFLOW).replace(
            'helm uninstall "$RELEASE_NAME" -n "$NAMESPACE" --wait --timeout 10m',
            'helm uninstall "$RELEASE_NAME" -n "$NAMESPACE"',
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("helm uninstall" in error for error in errors), errors
        )

    def test_post_deploy_smoke_runs_the_smoke_script(self) -> None:
        text = read(WORKFLOW).replace(
            "bash scripts/smoke.sh",
            "true",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("smoke.sh" in error for error in errors), errors
        )

    def test_post_deploy_smoke_uses_port_forwards_and_cleans_up(self) -> None:
        text = read(WORKFLOW).replace(
            'kubectl -n "$NAMESPACE" port-forward "svc/${RELEASE_NAME}-stratum-api"',
            'kubectl -n "$NAMESPACE" get service',
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("port-forward" in error for error in errors), errors)

        text = read(WORKFLOW).replace(
            "trap 'kill \"$API_PID\" \"$JAEGER_PID\" 2>/dev/null || true' EXIT",
            "trap 'true' EXIT",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("trap" in error for error in errors), errors)

    def test_post_deploy_smoke_uses_the_seed_key_secret(self) -> None:
        text = read(WORKFLOW).replace(
            "API_KEY: ${{ secrets.SEED_API_KEY }}",
            "API_KEY: dev-key-stratum",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("SEED_API_KEY" in error for error in errors), errors
        )

    def test_workflow_has_rollback_check(self) -> None:
        text = read(WORKFLOW).replace(
            "      - name: Check rollback path\n",
            "      - name: Other check\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("Check rollback path" in error for error in errors), errors
        )

    def test_rollback_check_validates_histories_with_the_script(self) -> None:
        text = read(WORKFLOW).replace(
            "scripts/ci/check_helm_rollback.py",
            "scripts/ci/other.py",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("check_helm_rollback.py" in error for error in errors), errors
        )

    def test_rollback_check_verifies_previous_manifests(self) -> None:
        text = read(WORKFLOW).replace(
            'helm get manifest "$RELEASE_NAME" -n "$NAMESPACE" --revision "$APP_ROLLBACK_REVISION"',
            'helm status "$RELEASE_NAME" -n "$NAMESPACE"',
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("helm get manifest" in error for error in errors), errors
        )

    def test_rollback_check_uses_release_variables(self) -> None:
        text = read(WORKFLOW).replace(
            '--release "$RELEASE_NAME"',
            "--release stratum",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("RELEASE_NAME" in error for error in errors), errors
        )

    def test_rollback_and_smoke_run_after_the_chart_deploy(self) -> None:
        text = read(WORKFLOW)
        deploy = text.find('helm upgrade --install "$RELEASE_NAME" infra/helm/stratum')
        rollback = text.find("      - name: Check rollback path")
        smoke = text.find("      - name: Post-deploy smoke")
        rollback_on_failure = text.find("      - name: Roll back on smoke failure")
        self.assertNotEqual(-1, deploy)
        self.assertNotEqual(-1, rollback)
        self.assertNotEqual(-1, smoke)
        self.assertNotEqual(-1, rollback_on_failure)
        self.assertLess(deploy, rollback)
        self.assertLess(rollback, smoke)
        self.assertLess(smoke, rollback_on_failure)

    def test_repo_checks_pass(self) -> None:
        self.assertEqual([], check_deploy_safety.check_repo(REPO))

    def test_missing_files_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_deploy_safety.check_repo(Path(tmp))
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
