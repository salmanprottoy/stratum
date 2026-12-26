import json
import os
import shutil
import subprocess
import tempfile
import time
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
    ("azapi_resource", "documents_container"),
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

    def test_budget_amount_must_be_at_least_one(self) -> None:
        text = read(VARIABLES).replace(
            "condition     = var.monthly_budget_amount >= 1",
            "condition     = var.monthly_budget_amount > 0",
            1,
        )
        self.assertNotEqual(text, read(VARIABLES))
        errors = check_deploy_safety.check_terraform_text(read(MAIN), text)
        self.assertTrue(
            any("monthly_budget_amount" in error and "at least 1" in error for error in errors),
            errors,
        )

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

    def test_quoted_heredoc_marker_does_not_hide_lifecycle(self) -> None:
        text = read(MAIN)
        start = text.index('resource "azurerm_storage_account" "main"')
        lifecycle = text.index("  lifecycle {", start)
        mutated = text[:lifecycle] + '  notes = "<<EOF"\n' + text[lifecycle:]
        self.assertEqual(
            [], check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        )

    def test_quoted_delimiter_heredoc_cannot_hide_removed_lifecycle(self) -> None:
        text = remove_lifecycle(read(MAIN), "azurerm_management_lock", "resource_group")
        old = '  notes      = "Stratum deployment guardrail (ticket 34): remove only through a reviewed teardown."'
        new = (
            '  notes      = <<"EOT"\n'
            "    lifecycle {\n"
            "      prevent_destroy = true\n"
            "    }\n"
            "EOT"
        )
        self.assertIn(old, text)
        mutated = text.replace(old, new, 1)
        errors = check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        self.assertTrue(
            any(
                "lock" in error.lower() and "prevent_destroy" in error
                for error in errors
            ),
            errors,
        )

    def test_block_comment_marker_inside_heredoc_does_not_hide_lifecycle(self) -> None:
        text = read(MAIN)
        start = text.index('resource "azurerm_management_lock" "resource_group"')
        notes = text.index("  notes      = \"", start)
        line_end = text.index("\n", notes)
        replacement = (
            "  notes      = <<-EOT\n"
            "    /* not a block comment\n"
            "  EOT"
        )
        mutated = text[:notes] + replacement + text[line_end:]
        self.assertEqual(
            [], check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        )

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

    def test_prevent_destroy_inside_heredoc_does_not_count(self) -> None:
        text = remove_lifecycle(read(MAIN), "azurerm_management_lock", "resource_group")
        old = '  notes      = "Stratum deployment guardrail (ticket 34): remove only through a reviewed teardown."'
        new = (
            "  notes      = <<-EOT\n"
            "    lifecycle {\n"
            "      prevent_destroy = true\n"
            "    }\n"
            "  EOT"
        )
        self.assertIn(old, text)
        mutated = text.replace(old, new, 1)
        errors = check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        self.assertTrue(
            any("lock" in error.lower() and "prevent_destroy" in error for error in errors),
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

    def test_bootstrap_rejects_budget_amount_below_one(self) -> None:
        for old, new in (
            ('[ "$((10#$BUDGET_INTEGER))" -lt 1 ]', '[ "$((10#$BUDGET_INTEGER))" -lt 0 ]'),
            ('echo "error: MONTHLY_BUDGET_AMOUNT must be at least 1" >&2', 'echo "error: bad budget" >&2'),
        ):
            with self.subTest(old=old):
                text = read(BOOTSTRAP).replace(old, new, 1)
                self.assertNotEqual(text, read(BOOTSTRAP))
                errors = check_deploy_safety.check_bootstrap_text(text)
                self.assertTrue(
                    any("MONTHLY_BUDGET_AMOUNT" in error and "1" in error for error in errors),
                    errors,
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

    def test_commented_out_bootstrap_blob_update_does_not_count(self) -> None:
        text = read(BOOTSTRAP).replace(
            "az storage account blob-service-properties update",
            "# az storage account blob-service-properties update",
            1,
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("blob" in error.lower() and "versioning" in error.lower() for error in errors),
            errors,
        )

    def test_commented_out_bootstrap_variable_writes_do_not_count(self) -> None:
        for name in ("BUDGET_ALERT_EMAIL", "MONTHLY_BUDGET_AMOUNT"):
            with self.subTest(name=name):
                text = read(BOOTSTRAP).replace(
                    f"  gh variable set {name}",
                    f"  # gh variable set {name}",
                    1,
                )
                self.assertNotEqual(text, read(BOOTSTRAP))
                errors = check_deploy_safety.check_bootstrap_text(text)
                self.assertTrue(any(name in error for error in errors), errors)

    def test_bootstrap_blob_update_options_must_be_exact(self) -> None:
        original = read(BOOTSTRAP)
        commented = original.replace(
            "  --delete-retention-days 30 \\\n  --output none\n",
            "  --output none\n# --delete-retention-days 30\n",
            1,
        )
        self.assertNotEqual(commented, original)
        errors = check_deploy_safety.check_bootstrap_text(commented)
        self.assertTrue(any("--delete-retention-days" in error for error in errors), errors)

        wrong_days = original.replace("--delete-retention-days 30", "--delete-retention-days 300", 1)
        errors = check_deploy_safety.check_bootstrap_text(wrong_days)
        self.assertTrue(any("--delete-retention-days" in error for error in errors), errors)

        later_command = original.replace(
            "  --enable-delete-retention true \\\n  --delete-retention-days 30 \\\n  --output none\n",
            "  --enable-delete-retention true \\\n  --output none ; echo --delete-retention-days 30\n",
            1,
        )
        self.assertNotEqual(later_command, original)
        errors = check_deploy_safety.check_bootstrap_text(later_command)
        self.assertTrue(any("--delete-retention-days" in error for error in errors), errors)

    def test_bootstrap_lock_lookup_failures_must_exit_nonzero(self) -> None:
        original = read(BOOTSTRAP)
        cases = (
            (
                'echo "error: failed to resolve state resource group ID; refusing to create a lock" >&2\n  exit 1',
                'echo "error: failed to resolve state resource group ID; refusing to create a lock" >&2\n  exit 0',
                "az group show",
            ),
            (
                'echo "error: failed to read existing state resource group locks; refusing to create a lock" >&2\n  exit 1',
                'echo "error: failed to read existing state resource group locks; refusing to create a lock" >&2\n  exit 0',
                "az lock list",
            ),
        )
        group_exit = (
            'echo "error: failed to resolve state resource group ID; refusing to create a lock" >&2\n  exit 1'
        )
        lock_exit = (
            'echo "error: failed to read existing state resource group locks; refusing to create a lock" >&2\n  exit 1'
        )
        cases = list(cases) + [
            (group_exit, group_exit.replace("  exit 1", '  echo "exit 1"'), "az group show"),
            (group_exit, group_exit.replace("  exit 1", "  exit 256"), "az group show"),
            (lock_exit, lock_exit.replace("  exit 1", '  echo "exit 1"'), "az lock list"),
            (lock_exit, lock_exit.replace("  exit 1", "  exit 256"), "az lock list"),
        ]
        for old, new, expected in cases:
            with self.subTest(expected=expected, new=new):
                self.assertIn(old, original)
                text = original.replace(old, new, 1)
                errors = check_deploy_safety.check_bootstrap_text(text)
                self.assertTrue(
                    any(expected in error and "fail" in error.lower() for error in errors),
                    errors,
                )


class BootstrapExecutionTest(unittest.TestCase):
    def run_bootstrap(
        self,
        lock_level: Optional[str] = None,
        lock_error: bool = False,
        group_id: Optional[str] = None,
        group_error: bool = False,
        child_lock: bool = False,
        with_gh: bool = True,
        monthly_budget: str = "100",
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
                    "MONTHLY_BUDGET_AMOUNT": monthly_budget,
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

    def test_bootstrap_rejects_monthly_budget_below_one(self) -> None:
        for amount in ("0", "0.0", "0.5", "0.99"):
            with self.subTest(amount=amount):
                result, az_log, _ = self.run_bootstrap(monthly_budget=amount)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("MONTHLY_BUDGET_AMOUNT must be at least 1", result.stderr)
                self.assertNotIn("storage container create", az_log)

    def test_bootstrap_accepts_monthly_budget_of_one(self) -> None:
        for amount in ("1", "1.0", "1.50"):
            with self.subTest(amount=amount):
                result, _, gh_log = self.run_bootstrap(monthly_budget=amount)
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertIn(
                    f"variable set MONTHLY_BUDGET_AMOUNT --body {amount}", gh_log
                )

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

    def test_curl_timeout_after_line_continuation_is_accepted(self) -> None:
        text = (
            "curl -fsS \\\n"
            "  --max-time 5 http://example.test/readyz >/dev/null\n"
        )
        self.assertEqual([], check_deploy_safety.check_smoke_text(text))

    def test_curl_option_split_across_line_continuation_is_accepted(self) -> None:
        text = "curl -fsS --max-ti\\\nme 5 http://example.test/readyz >/dev/null\n"
        self.assertEqual([], check_deploy_safety.check_smoke_text(text))

    def test_echo_mentioning_curl_is_accepted(self) -> None:
        self.assertEqual(
            [], check_deploy_safety.check_smoke_text('echo "Waiting for curl"\n')
        )

    def test_command_substitution_curl_without_timeout_is_rejected(self) -> None:
        errors = check_deploy_safety.check_smoke_text(
            'body="$(curl -fsS http://example.test/readyz)"\n'
        )
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_command_substitution_with_apostrophe_in_double_quotes_is_rejected(self) -> None:
        errors = check_deploy_safety.check_smoke_text(
            'echo "It\'s $(curl -fsS https://example.test)"\n'
        )
        self.assertTrue(any("--max-time" in error for error in errors), errors)
        self.assertEqual(
            [],
            check_deploy_safety.check_smoke_text(
                'echo "It\'s $(curl -fsS --max-time 5 https://example.test)"\n'
            ),
        )

    def test_indented_continuation_preserves_meaningful_whitespace(self) -> None:
        text = "  curl --max-ti\\\n  me 5 https://example.test\n"
        errors = check_deploy_safety.check_smoke_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)
        self.assertEqual(
            ["curl --max-ti  me 5 https://example.test"],
            check_deploy_safety._logical_shell_lines(text),
        )

    def test_env_prefixed_curl_without_timeout_is_rejected(self) -> None:
        errors = check_deploy_safety.check_smoke_text(
            'NO_PROXY=localhost curl -fsS http://example.test/readyz\n'
        )
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_wrapper_prefixed_curl_without_timeout_is_rejected(self) -> None:
        for prefix in ("command", "env", "exec"):
            with self.subTest(prefix=prefix):
                errors = check_deploy_safety.check_smoke_text(
                    f"{prefix} curl -fsS http://example.test/readyz\n"
                )
                self.assertTrue(any("--max-time" in error for error in errors), errors)
                self.assertEqual(
                    [],
                    check_deploy_safety.check_smoke_text(
                        f"{prefix} curl -fsS --max-time 5 http://example.test/readyz\n"
                    ),
                )
        self.assertEqual(
            [],
            check_deploy_safety.check_smoke_text(
                "env -u NO_PROXY FOO=bar curl -fsS --max-time 5 http://example.test\n"
            ),
        )
        self.assertEqual(
            [],
            check_deploy_safety.check_smoke_text("command -v curl >/dev/null\n"),
        )

    def test_curl_timeout_is_required_per_transfer(self) -> None:
        for text in (
            "curl --max-time 5 https://a.test --next https://b.test\n",
            "curl -m 5 https://a.test -: https://b.test\n",
            "curl --next --max-time 5 https://b.test\n",
        ):
            with self.subTest(text=text):
                errors = check_deploy_safety.check_smoke_text(text)
                self.assertTrue(
                    any("--max-time" in error and "transfer" in error for error in errors),
                    errors,
                )
        for text in (
            "curl --max-time 5 https://a.test --next --max-time 5 https://b.test\n",
            "curl -m 5 https://a.test -: -m 5 https://b.test\n",
        ):
            with self.subTest(text=text):
                self.assertEqual([], check_deploy_safety.check_smoke_text(text))

    def test_curl_short_timeout_option_is_enforced(self) -> None:
        cases = (
            "curl --max-time 5 -m 0 https://example.test/readyz\n",
            "curl -m 0 --max-time 5 https://example.test/readyz\n",
            "curl -m0 https://example.test/readyz\n",
        )
        for text in cases:
            with self.subTest(text=text):
                errors = check_deploy_safety.check_smoke_text(text)
                self.assertTrue(any("--max-time" in error for error in errors), errors)
        self.assertEqual(
            [], check_deploy_safety.check_smoke_text("curl -m 5 https://example.test\n")
        )
        self.assertEqual(
            [], check_deploy_safety.check_smoke_text("curl -m5 https://example.test\n")
        )

    def test_quoted_heredoc_markers_are_literal_text(self) -> None:
        for prefix in ("echo 'expected <<EOF'", 'echo "expected <<EOF"'):
            with self.subTest(prefix=prefix):
                text = f"{prefix}\ncurl -fsS http://example.test/readyz\n"
                errors = check_deploy_safety.check_smoke_text(text)
                self.assertTrue(any("--max-time" in error for error in errors), errors)
        self.assertEqual(
            [],
            check_deploy_safety.check_smoke_text(
                "cat <<'EOF'\ncurl -fsS http://example.test/readyz\nEOF\n"
            ),
        )
        self.assertEqual(
            [],
            check_deploy_safety.check_smoke_text(
                'cat <<"EOF"\ncurl -fsS http://example.test/readyz\nEOF\n'
            ),
        )

    def test_curl_url_fragment_is_not_a_comment(self) -> None:
        self.assertEqual(
            [],
            check_deploy_safety.check_smoke_text(
                "curl -fsS --max-time 5 http://example.test/readyz#ready >/dev/null\n"
            ),
        )

    def test_curl_timeout_in_trailing_comment_is_rejected(self) -> None:
        text = "curl -fsS http://example.test/readyz >/dev/null # --max-time 5\n"
        errors = check_deploy_safety.check_smoke_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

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
                "        id: smoke\n",
                '        id: smoke\n        "if": false\n',
                "Post-deploy smoke",
            ),
            (
                "      - name: Check rollback path\n",
                "      - name: Check rollback path\n        if: false\n",
                "Check rollback path",
            ),
            (
                "      - name: Check rollback path\n",
                "      - name: Check rollback path\n        'if': false\n",
                "Check rollback path",
            ),
            (
                "      - name: Check required configuration\n",
                "      - name: Check required configuration\n        if: false\n",
                "Check required configuration",
            ),
            (
                "      - name: Reserve job time for smoke and recovery\n",
                "      - name: Reserve job time for smoke and recovery\n        if: false\n",
                "Reserve job time for smoke and recovery",
            ),
            (
                "      - name: Record job start time\n",
                "      - name: Record job start time\n        if: false\n",
                "Record job start time",
            ),
            (
                "      - name: Record application release state\n",
                "      - name: Record application release state\n        if: false\n",
                "Record application release state",
            ),
            (
                "      - name: Deploy chart\n",
                "      - name: Deploy chart\n        if: false\n",
                "Deploy chart",
            ),
            (
                "      - name: Terraform plan\n",
                "      - name: Terraform plan\n        if: false\n",
                "Terraform plan",
            ),
            (
                "      - name: Terraform apply\n",
                "      - name: Terraform apply\n        if: false\n",
                "Terraform apply",
            ),
            (
                "      - name: Build and push images\n",
                "      - name: Build and push images\n        if: false\n",
                "Build and push images",
            ),
            (
                "      - name: Connect to AKS\n",
                "      - name: Connect to AKS\n        if: false\n",
                "Connect to AKS",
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
        for value in ("True", "${{ true }}", '"true"'):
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

    def test_quoted_continue_on_error_false_is_accepted(self) -> None:
        old = "        id: smoke\n"
        text = read(WORKFLOW).replace(
            old,
            old + '        "continue-on-error": false\n',
            1,
        )
        self.assertEqual([], check_deploy_safety.check_workflow_text(text))

    def test_quoted_continue_on_error_true_is_rejected(self) -> None:
        old = "        id: smoke\n"
        for key in ('"continue-on-error"', "'continue-on-error'"):
            for value in ("true", "True", "${{ true }}"):
                with self.subTest(key=key, value=value):
                    self.assertIn(old, read(WORKFLOW))
                    text = read(WORKFLOW).replace(
                        old,
                        old + f"        {key}: {value}\n",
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

    def test_workflow_record_release_state_before_deploy(self) -> None:
        text = read(WORKFLOW)
        self.assertIn("      - name: Record application release state\n", text)
        self.assertIn("APP_RELEASE_LIVE_BEFORE_DEPLOY", text)
        self.assertIn('echo "APP_ROLLBACK_REVISION=uninstall" >> "$GITHUB_ENV"', text)
        self.assertLess(
            text.index("      - name: Record application release state\n"),
            text.index("      - name: Deploy chart\n"),
        )

    def test_workflow_records_deployed_revision_and_migrations(self) -> None:
        text = read(WORKFLOW)
        self.assertIn("APP_DEPLOYED_REVISION", text)
        self.assertIn("APP_MIGRATIONS_APPLIED", text)
        self.assertIn("DEPLOY_RELEASE_MARKER", text)
        self.assertIn('--description "$DEPLOY_RELEASE_MARKER"', text)
        self.assertIn("--app-was-live \"$APP_RELEASE_LIVE_BEFORE_DEPLOY\"", text)
        self.assertIn('UPGRADE_OUTPUT="$(helm upgrade --install', text)
        self.assertIn("python3 scripts/ci/helm_state.py upgrade-revision", text)
        self.assertIn(
            'python3 scripts/ci/helm_state.py migration-record --status "$MIGRATE_STATUS"',
            text,
        )
        self.assertIn(
            'python3 scripts/ci/helm_state.py owned-revision --revision "$APP_DEPLOYED_REVISION" --marker "$DEPLOY_RELEASE_MARKER"',
            text,
        )
        self.assertIn(
            'if [ "$APP_DEPLOYED_REVISION" != "${APP_EXPECTED_DEPLOYED_REVISION:-}" ]; then',
            text,
        )
        self.assertIn(
            'echo "APP_EXPECTED_DEPLOYED_REVISION=$((APP_ROLLBACK_REVISION + 1))" >> "$GITHUB_ENV"',
            text,
        )
        self.assertIn(
            'echo "APP_EXPECTED_DEPLOYED_REVISION=$((APP_HIGHEST_RETAINED_REVISION + 1))" >> "$GITHUB_ENV"',
            text,
        )
        self.assertIn(
            'echo "Migrate hook record: APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED"',
            text,
        )
        self.assertIn(
            'echo "- Migrate hook record: \\`APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED\\`" >> "$GITHUB_STEP_SUMMARY"',
            text,
        )

    def test_deploy_revision_baseline_runtime(self) -> None:
        text = read(WORKFLOW)
        start = text.index("          APP_DEPLOYED_REVISION=unknown\n")
        marker = '          echo "APP_DEPLOYED_REVISION=$APP_DEPLOYED_REVISION" >> "$GITHUB_ENV"\n'
        end = text.index(marker, start) + len(marker)
        script = "set -euo pipefail\n" + "\n".join(
            line[10:] if line.startswith("          ") else line
            for line in text[start:end].splitlines()
        ) + "\n"
        cases = (
            ("3", "REVISION: 3\n", "3"),
            ("3", "REVISION: 4\n", "unknown"),
            ("1", "REVISION: 1\n", "1"),
            ("3", "REVISION: 2\n", "unknown"),
            ("", "REVISION: 1\n", "unknown"),
            ("3", "not helm output\n", "unknown"),
        )
        for expected_revision, output, expected in cases:
            with self.subTest(expected_revision=expected_revision, output=output), tempfile.TemporaryDirectory() as tmp:
                env_file = Path(tmp) / "github_env"
                env_file.write_text("")
                env = os.environ.copy()
                env.update(
                    {
                        "APP_EXPECTED_DEPLOYED_REVISION": expected_revision,
                        "UPGRADE_OUTPUT": output,
                        "GITHUB_ENV": str(env_file),
                    }
                )
                result = subprocess.run(
                    ["bash", "-c", script],
                    cwd=REPO,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(
                    f"APP_DEPLOYED_REVISION={expected}\n", env_file.read_text()
                )

    def test_application_baseline_retained_history_runtime(self) -> None:
        text = read(WORKFLOW)
        start = text.index("      - name: Record application release state\n")
        run = text.index("        run: |\n", start) + len("        run: |\n")
        end = text.index("\n      - ", run)
        script = "set -euo pipefail\n" + "\n".join(
            line[10:] if line.startswith("          ") else line
            for line in text[run:end].splitlines()
        ) + "\n"
        cases = (
            (
                "verified absent release",
                [],
                "",
                False,
                "APP_ROLLBACK_REVISION=uninstall\nAPP_EXPECTED_DEPLOYED_REVISION=1\n",
                None,
            ),
            (
                "non-live retained",
                [{"name": "stratum", "status": "uninstalled"}],
                json.dumps(
                    [
                        {"revision": 1, "status": "uninstalled"},
                        {"revision": 2, "status": "uninstalled"},
                    ]
                ),
                False,
                "APP_RELEASE_LIVE_BEFORE_DEPLOY=false\nAPP_ROLLBACK_REVISION=uninstall\nAPP_EXPECTED_DEPLOYED_REVISION=3\n",
                None,
            ),
            (
                "non-live retained history lookup failure",
                [{"name": "stratum", "status": "uninstalled"}],
                "",
                True,
                None,
                "could not resolve retained Helm history",
            ),
            (
                "live release",
                [{"name": "stratum", "status": "deployed"}],
                json.dumps(
                    [
                        {"revision": 1, "status": "superseded"},
                        {"revision": 2, "status": "deployed"},
                    ]
                ),
                False,
                "APP_RELEASE_LIVE_BEFORE_DEPLOY=true\nAPP_ROLLBACK_REVISION=2\nAPP_EXPECTED_DEPLOYED_REVISION=3\n",
                None,
            ),
            (
                "invalid retained history",
                [{"name": "stratum", "status": "uninstalled"}],
                json.dumps([{"revision": "bad", "status": "uninstalled"}]),
                False,
                None,
                "could not resolve retained Helm history",
            ),
        )
        for (
            label,
            releases,
            history,
            history_failure,
            expected,
            expected_error,
        ) in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                bin_dir = tmp_path / "bin"
                bin_dir.mkdir()
                fake_helm = bin_dir / "helm"
                fake_helm.write_text(
                    "#!/usr/bin/env bash\n"
                    "case \"$*\" in\n"
                    "  list*) printf '%s\\n' \"$FAKE_HELM_LIST\" ;;\n"
                    "  history*)\n"
                    "    if [ -n \"${FAKE_HISTORY_MISSING:-}\" ]; then exit 1; fi\n"
                    "    printf '%s\\n' \"$FAKE_HELM_HISTORY\" ;;\n"
                    "  get*) exit 0 ;;\n"
                    "  *) exit 1 ;;\n"
                    "esac\n"
                )
                fake_helm.chmod(0o755)
                env_file = tmp_path / "github_env"
                env_file.write_text("")
                env = os.environ.copy()
                env.update(
                    {
                        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                        "NAMESPACE": "stratum",
                        "RELEASE_NAME": "stratum",
                        "GITHUB_ENV": str(env_file),
                        "FAKE_HELM_LIST": json.dumps(releases),
                        "FAKE_HELM_HISTORY": history,
                    }
                )
                if history_failure:
                    env["FAKE_HISTORY_MISSING"] = "1"
                result = subprocess.run(
                    ["bash", "-c", script],
                    cwd=REPO,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                if expected is None:
                    self.assertNotEqual(0, result.returncode)
                    if expected_error is not None:
                        self.assertIn(expected_error, result.stderr)
                else:
                    self.assertEqual(0, result.returncode, result.stderr)
                    lines = env_file.read_text().splitlines()
                    for line in expected.splitlines():
                        self.assertIn(line, lines)

    def test_workflow_deploy_migration_evidence_must_be_published(self) -> None:
        old = '          echo "Migrate hook record: APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED"\n'
        self.assertIn(old, read(WORKFLOW))
        errors = check_deploy_safety.check_workflow_text(
            read(WORKFLOW).replace(old, "", 1)
        )
        self.assertTrue(
            any("migration hook record" in error for error in errors), errors
        )

    def test_smoke_failure_recovery_runtime(self) -> None:
        text = read(WORKFLOW)
        start = text.index("      - name: Roll back on smoke failure\n")
        run = text.index("        run: |\n", start) + len("        run: |\n")
        end = text.index("\n      - ", run)
        script = "set -euo pipefail\n" + "\n".join(
            line[10:] if line.startswith("          ") else line
            for line in text[run:end].splitlines()
        ) + "\n"
        marker = "deploy-123-1"
        cases = (
            (
                "1",
                "2",
                marker,
                [{"revision": 2, "status": "deployed", "description": marker}],
                "automatic rollback of an existing release is disabled",
                False,
                False,
            ),
            (
                "uninstall",
                "1",
                marker,
                [{"revision": 1, "status": "deployed", "description": marker}],
                "used the verified rollback path",
                True,
                False,
            ),
            (
                "uninstall",
                "1",
                marker,
                [{"revision": 1, "status": "deployed", "description": "other"}],
                "cannot confirm the current Helm release",
                False,
                False,
            ),
            (
                "1",
                "unknown",
                marker,
                [{"revision": 1, "status": "deployed", "description": marker}],
                "deployed revision is unknown",
                False,
                False,
            ),
        )
        for rollback, deployed, release_marker, history, expected, allow_uninstall, allow_rollback in cases:
            with self.subTest(expected=expected, deployed=deployed), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                bin_dir = tmp_path / "bin"
                bin_dir.mkdir()
                helm_log = tmp_path / "helm.log"
                fake_helm = bin_dir / "helm"
                fake_helm.write_text(
                    "#!/usr/bin/env bash\n"
                    "printf '%s\\n' \"$*\" >> \"$FAKE_HELM_LOG\"\n"
                    "case \"$*\" in\n"
                    "  history*) printf '%s\\n' \"$FAKE_HELM_HISTORY\" ;;\n"
                    "  uninstall*|rollback*) exit 0 ;;\n"
                    "  *) exit 1 ;;\n"
                    "esac\n"
                )
                fake_helm.chmod(0o755)
                env = os.environ.copy()
                env.update(
                    {
                        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                        "NAMESPACE": "stratum",
                        "RELEASE_NAME": "stratum",
                        "DEPLOY_RELEASE_MARKER": marker,
                        "APP_DEPLOYED_REVISION": deployed,
                        "APP_ROLLBACK_REVISION": rollback,
                        "APP_MIGRATIONS_APPLIED": "false",
                        "FAKE_HELM_LOG": str(helm_log),
                        "FAKE_HELM_HISTORY": __import__("json").dumps(history),
                    }
                )
                result = subprocess.run(
                    ["bash", "-c", script],
                    cwd=REPO,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertIn(expected, result.stdout + result.stderr)
                calls = helm_log.read_text() if helm_log.exists() else ""
                if allow_uninstall:
                    self.assertIn("uninstall stratum -n stratum", calls)
                else:
                    self.assertNotIn("uninstall", calls)
                if not allow_rollback:
                    self.assertNotIn("rollback", calls)

    def test_workflow_pins_tested_helm_version(self) -> None:
        text = read(WORKFLOW)
        old = "        with:\n          version: v3.18.4\n"
        self.assertIn(old, text)
        for replacement in ("", "        with:\n          version: v4.3.3\n"):
            with self.subTest(replacement=replacement):
                errors = check_deploy_safety.check_workflow_text(
                    text.replace(old, replacement, 1)
                )
                self.assertTrue(
                    any("setup-helm" in error and "Helm" in error for error in errors),
                    errors,
                )

    def test_workflow_binds_recovery_to_release_marker_and_revision(self) -> None:
        base = read(WORKFLOW)
        cases = (
            (
                '          echo "DEPLOY_RELEASE_MARKER=deploy-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}" >> "$GITHUB_ENV"',
                '          echo "DEPLOY_RELEASE_MARKER=static" >> "$GITHUB_ENV"',
                "DEPLOY_RELEASE_MARKER",
            ),
            (
                '            --description "$DEPLOY_RELEASE_MARKER" \\\n',
                "",
                "deployment marker",
            ),
            (
                'python3 scripts/ci/helm_state.py owned-revision --revision "$APP_DEPLOYED_REVISION" --marker "$DEPLOY_RELEASE_MARKER"',
                'python3 scripts/ci/helm_state.py latest-revision',
                "marker",
            ),
        )
        for old, new, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(old, base)
                errors = check_deploy_safety.check_workflow_text(
                    base.replace(old, new, 1)
                )
                self.assertTrue(
                    any(expected.lower() in error.lower() for error in errors), errors
                )

    def test_workflow_bounds_migrate_log_lookup(self) -> None:
        base = read(WORKFLOW)
        cases = (
            (
                'get pods --request-timeout=10s -l "job-name=${RELEASE_NAME}-stratum-migrate" -o name',
                'get pods -l "job-name=${RELEASE_NAME}-stratum-migrate" -o name',
            ),
            (
                'logs --request-timeout=10s "$pod"',
                'logs "$pod"',
            ),
        )
        for old, new in cases:
            with self.subTest(old=old):
                self.assertIn(old, base)
                errors = check_deploy_safety.check_workflow_text(
                    base.replace(old, new, 1)
                )
                self.assertTrue(
                    any(
                        "request-timeout" in error or "bound" in error.lower()
                        for error in errors
                    ),
                    errors,
                )

    def test_workflow_rejects_deployed_revision_not_following_baseline(self) -> None:
        old = '            if [ "$APP_DEPLOYED_REVISION" != "${APP_EXPECTED_DEPLOYED_REVISION:-}" ]; then\n'
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(old, "            if false; then\n", 1)
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("expected baseline" in error for error in errors), errors)

    def test_workflow_requires_retained_history_expected_revision(self) -> None:
        old = '            echo "APP_EXPECTED_DEPLOYED_REVISION=$((APP_HIGHEST_RETAINED_REVISION + 1))" >> "$GITHUB_ENV"\n'
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(
            old,
            '            echo "APP_EXPECTED_DEPLOYED_REVISION=1" >> "$GITHUB_ENV"\n',
            1,
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("retained" in error.lower() for error in errors), errors)

    def test_deploy_migration_recording_uses_helper_results(self) -> None:
        text = read(WORKFLOW)
        start = text.index("          APP_MIGRATIONS_APPLIED=unknown\n")
        marker = '          echo "APP_MIGRATIONS_APPLIED=$APP_MIGRATIONS_APPLIED" >> "$GITHUB_ENV"\n'
        end = text.index(marker, start) + len(marker)
        block = text[start:end]
        script = "set -euo pipefail\n" + "\n".join(
            line[10:] if line.startswith("          ") else line
            for line in block.splitlines()
        ) + "\n"
        cases = (
            ('{"msg":"migrations applied","versions":[]}', "0", "false"),
            ('{"msg":"migrations applied","versions":null}', "0", "false"),
            ('{"msg":"migrations applied","versions":["0001_init"]}', "0", "true"),
            ('{"msg":"migrations applied"}', "0", "unknown"),
            ("not json", "0", "unknown"),
            ('{"msg":"migrations applied","versions":["0001_init"]}', "1", "unknown"),
        )
        for logs, status, expected in cases:
            with self.subTest(logs=logs, status=status), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                bin_dir = tmp_path / "bin"
                bin_dir.mkdir()
                fake_kubectl = bin_dir / "kubectl"
                fake_kubectl.write_text(
                    "#!/usr/bin/env python3\n"
                    "import os, sys\n"
                    "args = sys.argv[1:]\n"
                    "if 'get' in args:\n"
                    "    sys.stdout.write(os.environ.get('FAKE_MIGRATE_PODS', 'pod/stratum-stratum-migrate-abc') + '\\n')\n"
                    "    raise SystemExit(0)\n"
                    "if 'logs' in args:\n"
                    "    if os.environ.get('FAKE_KUBECTL_STATUS', '0') != '0':\n"
                    "        raise SystemExit(int(os.environ['FAKE_KUBECTL_STATUS']))\n"
                    "    sys.stdout.write(os.environ.get('FAKE_MIGRATE_LOGS', '') + '\\n')\n"
                    "    raise SystemExit(0)\n"
                    "raise SystemExit(2)\n"
                )
                fake_kubectl.chmod(0o755)
                env_file = tmp_path / "github_env"
                env_file.write_text("")
                env = os.environ.copy()
                env.update(
                    {
                        "PATH": f"{bin_dir}:{env.get('PATH', '')}",
                        "NAMESPACE": "stratum",
                        "RELEASE_NAME": "stratum",
                        "GITHUB_ENV": str(env_file),
                        "RUNNER_TEMP": str(tmp_path),
                        "FAKE_MIGRATE_LOGS": logs,
                        "FAKE_KUBECTL_STATUS": status,
                    }
                )
                result = subprocess.run(
                    ["bash", "-c", script],
                    cwd=REPO,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual(
                    f"APP_MIGRATIONS_APPLIED={expected}\n", env_file.read_text()
                )

    def test_rollback_refuses_foreign_revision_and_automatic_upgrade_rollback(self) -> None:
        mutations = (
            (
                '          if [ "$CURRENT_APP_REVISION" != "$APP_DEPLOYED_REVISION" ]; then\n',
                "          if false; then\n",
                "ownership",
            ),
            (
                '            echo "error: automatic rollback of an existing release is disabled because schema compatibility with baseline revision $APP_ROLLBACK_REVISION cannot be confirmed after an earlier failed upgrade; verify schema compatibility and roll back manually" >&2\n',
                "            true\n",
                "schema compatibility",
            ),
        )
        for old, new, keyword in mutations:
            with self.subTest(keyword=keyword):
                self.assertIn(old, read(WORKFLOW))
                text = read(WORKFLOW).replace(old, new, 1)
                errors = check_deploy_safety.check_workflow_text(text)
                self.assertTrue(
                    any(keyword in error.lower() for error in errors), errors
                )

    def test_rollback_refusal_branches_must_exit_nonzero(self) -> None:
        base = read(WORKFLOW)
        cases = (
            (
                '            if [ "$CURRENT_APP_REVISION" != "$APP_DEPLOYED_REVISION" ]; then\n',
                "\n            fi\n",
                "\n              exit 1\n",
                "ownership",
            ),
            (
                '          if [[ "$APP_ROLLBACK_REVISION" =~ ^[0-9]+$ ]]; then\n',
                "\n          elif",
                "\n            exit 1\n",
                "automatic rollback",
            ),
        )
        for condition, end_marker, exit_line, keyword in cases:
            with self.subTest(keyword=keyword):
                start = base.index(condition)
                fixture_end = base.index(end_marker, start)
                exit_at = base.index(exit_line, start)
                self.assertLess(exit_at, fixture_end)
                mutated = base[:exit_at] + base[exit_at + len(exit_line):]
                errors = check_deploy_safety.check_workflow_text(mutated)
                self.assertTrue(
                    any(
                        keyword in error.lower() and "exit" in error.lower()
                        for error in errors
                    ),
                    errors,
                )

    def test_rollback_rechecks_ownership_immediately_before_uninstall(self) -> None:
        old = '            check_owned_revision\n            helm uninstall "$RELEASE_NAME"'
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(
            old, '            helm uninstall "$RELEASE_NAME"', 1
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any(
                "ownership" in error.lower() and "uninstall" in error.lower()
                for error in errors
            ),
            errors,
        )

    def test_workflow_rejects_automatic_upgrade_rollback(self) -> None:
        old = '          if [[ "$APP_ROLLBACK_REVISION" =~ ^[0-9]+$ ]]; then\n'
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(
            old,
            old
            + '            helm rollback "$RELEASE_NAME" "$APP_ROLLBACK_REVISION" -n "$NAMESPACE" --wait --timeout 10m\n',
            1,
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("automatic Helm rollback" in error for error in errors), errors
        )

    def test_workflow_has_job_time_reserve_and_step_limits(self) -> None:
        text = read(WORKFLOW)
        self.assertIn("    timeout-minutes: 180\n", text)
        self.assertIn("      - name: Record job start time\n", text)
        self.assertLess(
            text.index("      - name: Record job start time\n"),
            text.index("      - name: Record application release state\n"),
        )
        self.assertLess(
            text.index("      - name: Record application release state\n"),
            text.index("      - name: Reserve job time for smoke and recovery\n"),
        )
        self.assertLess(
            text.index("      - name: Reserve job time for smoke and recovery\n"),
            text.index("      - name: Deploy chart\n"),
        )
        reserve_start = text.index("      - name: Reserve job time for smoke and recovery\n")
        reserve_end = text.index("      - name: ", reserve_start + 1)
        reserve = text[reserve_start:reserve_end]
        for setting in (
            "job_limit=180",
            "deploy_limit=65",
            "smoke_limit=20",
            "rollback_limit=25",
            "cleanup_margin=3",
            "reserve=$(( deploy_limit + smoke_limit + rollback_limit + cleanup_margin ))",
            'if [ "$elapsed" -gt $(( (job_limit - reserve) * 60 )) ]; then',
        ):
            self.assertIn(setting, reserve)
        self.assertIn("DEPLOY_JOB_STARTED_AT", reserve)
        deploy_start = text.index("      - name: Deploy chart\n")
        deploy_end = text.index("      - name: ", deploy_start + 1)
        self.assertIn("timeout-minutes: 65", text[deploy_start:deploy_end])
        smoke_start = text.index("      - name: Post-deploy smoke\n")
        smoke_end = text.index("      - name: ", smoke_start + 1)
        self.assertIn("timeout-minutes: 20", text[smoke_start:smoke_end])
        rollback_start = text.index("      - name: Roll back on smoke failure\n")
        rollback_end = text.index("      - name: ", rollback_start + 1)
        self.assertIn("timeout-minutes: 25", text[rollback_start:rollback_end])

    def test_workflow_job_time_guards_fail_closed(self) -> None:
        mutations = (
            (
                "      - name: Record job start time\n",
                "      - name: Other start time\n",
                "Record job start time",
            ),
            (
                '          echo "DEPLOY_JOB_STARTED_AT=$(date -u +%s)" >> "$GITHUB_ENV"',
                '          echo "DEPLOY_JOB_STARTED_AT=$(date -u -d "${{ github.run_started_at }}" +%s)" >> "$GITHUB_ENV"',
                "run_started_at",
            ),
            (
                '          if [ "$elapsed" -gt $(( (job_limit - reserve) * 60 )) ]; then',
                "          if false; then",
                "job budget",
            ),
            (
                "          reserve=$(( deploy_limit + smoke_limit + rollback_limit + cleanup_margin ))",
                "          reserve=113",
                "job budget",
            ),
            (
                "          job_limit=180\n",
                "          job_limit=70\n",
                "job budget",
            ),
            (
                "        timeout-minutes: 65\n",
                "        timeout-minutes: 20\n",
                "Deploy chart",
            ),
            (
                "        timeout-minutes: 25\n",
                "        timeout-minutes: 20\n",
                "Roll back on smoke failure",
            ),
        )
        for old, new, expected in mutations:
            with self.subTest(expected=expected, new=new):
                self.assertIn(old, read(WORKFLOW))
                text = read(WORKFLOW).replace(old, new, 1)
                errors = check_deploy_safety.check_workflow_text(text)
                self.assertTrue(
                    any(expected in error for error in errors), errors
                )

    def test_workflow_job_budget_is_validated_from_related_limits(self) -> None:
        text = read(WORKFLOW).replace(
            "    timeout-minutes: 180\n", "    timeout-minutes: 190\n", 1
        ).replace("          job_limit=180\n", "          job_limit=190\n", 1)
        self.assertEqual([], check_deploy_safety.check_workflow_text(text))

    def test_workflow_job_budget_low_time_branch_needs_its_own_exit(self) -> None:
        base = read(WORKFLOW)
        guard = (
            '          if [ "$elapsed" -gt $(( (job_limit - reserve) * 60 )) ]; then\n'
            '            echo "::error::fewer than ${reserve} minutes remain in the ${job_limit}-minute deploy job; refusing to deploy without upgrade, smoke and recovery time" >&2\n'
            "            exit 1\n"
            "          fi\n"
        )
        self.assertIn(guard, base)
        mutated_cases = (
            (
                "unrelated branch exit",
                '          if [ -z "${DEPLOY_JOB_STARTED_AT:-}" ]; then\n'
                "            exit 1\n"
                "          fi\n"
                '          if [ "$elapsed" -gt $(( (job_limit - reserve) * 60 )) ]; then\n'
                '            echo "::error::fewer than ${reserve} minutes remain in the ${job_limit}-minute deploy job; refusing to deploy without upgrade, smoke and recovery time" >&2\n'
                "          fi\n",
            ),
            (
                "nested conditional exit",
                '          if [ "$elapsed" -gt $(( (job_limit - reserve) * 60 )) ]; then\n'
                '            echo "::error::fewer than ${reserve} minutes remain in the ${job_limit}-minute deploy job; refusing to deploy without upgrade, smoke and recovery time" >&2\n'
                '            if [ -z "${DEPLOY_JOB_STARTED_AT:-}" ]; then\n'
                "              exit 1\n"
                "            fi\n"
                "          fi\n",
            ),
        )
        for label, replacement in mutated_cases:
            with self.subTest(label=label):
                errors = check_deploy_safety.check_workflow_text(
                    base.replace(guard, replacement, 1)
                )
                self.assertTrue(
                    any("fail before deploy" in error for error in errors), errors
                )

    def test_workflow_job_time_reserve_runtime_budget(self) -> None:
        text = read(WORKFLOW)
        start = text.index("      - name: Reserve job time for smoke and recovery\n")
        run = text.index("        run: |\n", start) + len("        run: |\n")
        end = text.index("\n      - ", run)
        script = "\n".join(
            line[10:] if line.startswith("          ") else line
            for line in text[run:end].splitlines()
        ) + "\n"
        now = int(time.time())
        for elapsed, expected in ((0, 0), (67 * 60, 0), (67 * 60 + 1, 1)):
            with self.subTest(elapsed=elapsed), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                bin_dir = tmp_path / "bin"
                bin_dir.mkdir()
                fake_date = bin_dir / "date"
                fake_date.write_text("#!/bin/sh\nprintf '%s\\n' \"$FAKE_NOW\"\n")
                fake_date.chmod(0o755)
                env = os.environ.copy()
                env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
                env["FAKE_NOW"] = str(now)
                env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary")
                env["DEPLOY_JOB_STARTED_AT"] = str(now - elapsed)
                result = subprocess.run(
                    ["bash", "-c", script],
                    cwd=REPO,
                    env=env,
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(expected, result.returncode, result.stderr)
                if expected:
                    self.assertIn("fewer than 113 minutes", result.stderr)

    def test_workflow_deploy_budget_covers_helm_timeout_phases(self) -> None:
        base = read(WORKFLOW)
        old = '            --timeout 10m)"\n'
        self.assertIn(old, base)
        tight = base.replace(old, '            --timeout 11m)"\n', 1)
        errors = check_deploy_safety.check_workflow_text(tight)
        self.assertTrue(
            any("Helm --timeout waits" in error for error in errors), errors
        )
        exact = tight.replace(
            "          deploy_limit=65\n", "          deploy_limit=67\n", 1
        ).replace("        timeout-minutes: 65\n", "        timeout-minutes: 67\n", 1)
        self.assertEqual([], check_deploy_safety.check_workflow_text(exact))

    def test_workflow_curl_requires_timeout_per_transfer(self) -> None:
        old = "          curl -fsS --max-time 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        self.assertIn(old, read(WORKFLOW))
        new = (
            "          curl -fsS --max-time 5 http://127.0.0.1:18080/readyz "
            "--next http://127.0.0.1:18080/readyz >/dev/null\n"
        )
        text = read(WORKFLOW).replace(old, new, 1)
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("--max-time" in error and "transfer" in error for error in errors),
            errors,
        )

    def test_workflow_curl_option_split_across_continuation_is_accepted(self) -> None:
        old = "          curl -fsS --max-time 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        new = (
            "          curl -fsS --max-ti\\\n"
            "          me 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        )
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(old, new, 1)
        self.assertEqual([], check_deploy_safety.check_workflow_text(text))

    def test_workflow_indented_continuation_preserves_shell_whitespace(self) -> None:
        old = "          curl -fsS --max-time 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        new = (
            "          curl -fsS --max-ti\\\n"
            "            me 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        )
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(old, new, 1)
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_workflow_curl_timeout_checked_in_block_scalar_variants(self) -> None:
        base = read(WORKFLOW)
        obs_start = base.index("      - name: Verify observability\n")
        marker = "        run: |\n"
        run_at = base.index(marker, obs_start)
        timed = "          curl -fsS --max-time 5 http://127.0.0.1:19090/-/ready >/dev/null\n"
        untimed = "          curl -fsS http://127.0.0.1:19090/-/ready >/dev/null\n"
        self.assertIn(timed, base)
        for variant in ("|-", "|+", ">", ">-", ">+"):
            with self.subTest(variant=variant):
                header = base[:run_at] + f"        run: {variant}\n" + base[run_at + len(marker):]
                self.assertEqual(
                    [], check_deploy_safety.check_workflow_text(header)
                )
                if variant.startswith("|"):
                    mutated = header.replace(timed, untimed, 1)
                    errors = check_deploy_safety.check_workflow_text(mutated)
                    self.assertTrue(
                        any("--max-time" in error for error in errors), errors
                    )

    def test_workflow_quoted_run_key_is_scanned_for_curl_timeouts(self) -> None:
        base = read(WORKFLOW)
        obs_start = base.index("      - name: Verify observability\n")
        marker = "        run: |\n"
        run_at = base.index(marker, obs_start)
        timed = "          curl -fsS --max-time 5 http://127.0.0.1:19090/-/ready >/dev/null\n"
        untimed = "          curl -fsS http://127.0.0.1:19090/-/ready >/dev/null\n"
        self.assertIn(timed, base)
        for key in ('"run"', "'run'"):
            with self.subTest(key=key):
                quoted = (
                    base[:run_at]
                    + f"        {key}: |\n"
                    + base[run_at + len(marker):]
                )
                self.assertEqual(
                    [], check_deploy_safety.check_workflow_text(quoted)
                )
                mutated = quoted.replace(timed, untimed, 1)
                errors = check_deploy_safety.check_workflow_text(mutated)
                self.assertTrue(
                    any("--max-time" in error for error in errors), errors
                )

    def test_workflow_folded_run_block_folds_command_lines(self) -> None:
        base = read(WORKFLOW)
        cleanup = "      - name: Clean up runner secret files\n"
        insert_at = base.index(cleanup)
        folded_step = (
            "      - name: Check folded curl\n"
            "        run: >\n"
            "          curl -fsS\n"
            "          --max-time 5 http://127.0.0.1:19090/-/ready >/dev/null\n\n"
        )
        valid = base[:insert_at] + folded_step + base[insert_at:]
        self.assertEqual([], check_deploy_safety.check_workflow_text(valid))
        unbounded = folded_step.replace("          --max-time 5 ", "")
        mutated = base[:insert_at] + unbounded + base[insert_at:]
        errors = check_deploy_safety.check_workflow_text(mutated)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

    def test_commented_out_workflow_safeguards_are_rejected(self) -> None:
        cases = (
            (
                "          bash scripts/smoke.sh\n",
                "          # bash scripts/smoke.sh\n",
                "smoke.sh",
            ),
            (
                '            helm get manifest "$RELEASE_NAME" -n "$NAMESPACE" --revision "$APP_ROLLBACK_REVISION" >/dev/null\n',
                '            # helm get manifest "$RELEASE_NAME" -n "$NAMESPACE" --revision "$APP_ROLLBACK_REVISION" >/dev/null\n',
                "helm get manifest",
            ),
            (
                "          rm -f \\\n",
                "          # rm -f \\\n",
                "rm -f",
            ),
            (
                "            BUDGET_ALERT_EMAIL \\\n",
                "            # BUDGET_ALERT_EMAIL \\\n",
                "BUDGET_ALERT_EMAIL",
            ),
            (
                '          if [ -n "${OTEL_ENDPOINT:-}" ] && [ "$OTEL_ENDPOINT" != "http://otel-collector.observability.svc.cluster.local:4317" ]; then\n',
                '          # if [ -n "${OTEL_ENDPOINT:-}" ] && [ "$OTEL_ENDPOINT" != "http://otel-collector.observability.svc.cluster.local:4317" ]; then\n',
                "OTEL_ENDPOINT",
            ),
        )
        for old, new, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(old, read(WORKFLOW))
                text = read(WORKFLOW).replace(old, new, 1)
                errors = check_deploy_safety.check_workflow_text(text)
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_curl_timeout_after_continuation_in_workflow_is_accepted(self) -> None:
        old = "          curl -fsS --max-time 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        new = (
            "          curl -fsS \\\n"
            "            --max-time 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        )
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(old, new, 1)
        self.assertEqual([], check_deploy_safety.check_workflow_text(text))

    def test_curl_timeout_in_trailing_comment_in_workflow_is_rejected(self) -> None:
        old = "          curl -fsS --max-time 5 http://127.0.0.1:18080/readyz >/dev/null\n"
        new = "          curl -fsS http://127.0.0.1:18080/readyz >/dev/null # --max-time 5\n"
        self.assertIn(old, read(WORKFLOW))
        text = read(WORKFLOW).replace(old, new, 1)
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("--max-time" in error for error in errors), errors)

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

    def test_workflow_removes_alertmanager_webhook_values(self) -> None:
        line = '            "$RUNNER_TEMP/stratum-alertmanager-values.json"'
        self.assertIn(line, read(WORKFLOW))
        text = read(WORKFLOW).replace(line + " \\\n", "", 1)
        self.assertNotEqual(text, read(WORKFLOW))
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("alertmanager" in error and "remove" in error for error in errors),
            errors,
        )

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

    def test_rollback_on_smoke_failure_uses_verified_uninstall(self) -> None:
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

    def test_post_deploy_smoke_echo_does_not_count_as_running_script(self) -> None:
        text = read(WORKFLOW).replace(
            "          bash scripts/smoke.sh\n",
            "          echo 'bash scripts/smoke.sh'\n",
            1,
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("smoke.sh" in error for error in errors), errors)

    def test_post_deploy_smoke_accepts_continued_command(self) -> None:
        text = read(WORKFLOW).replace(
            "          bash scripts/smoke.sh\n",
            "          bash \\\n            scripts/smoke.sh\n",
            1,
        )
        self.assertEqual([], check_deploy_safety.check_workflow_text(text))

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
        self.assertLess(deploy, smoke)
        self.assertLess(smoke, rollback_on_failure)
        self.assertLess(rollback_on_failure, rollback)

    def test_repo_checks_pass(self) -> None:
        self.assertEqual([], check_deploy_safety.check_repo(REPO))

    def test_missing_files_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_deploy_safety.check_repo(Path(tmp))
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
