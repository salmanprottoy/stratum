import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import check_deploy_safety

REPO = Path(__file__).resolve().parents[2]
MAIN = REPO / "infra/terraform/azure/main.tf"
VARIABLES = REPO / "infra/terraform/azure/variables.tf"
WORKFLOW = REPO / ".github/workflows/deploy.yml"
BOOTSTRAP = REPO / "scripts/ci/bootstrap_azure_oidc.sh"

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


class TerraformSafetyTest(unittest.TestCase):
    def test_current_terraform_passes(self):
        self.assertEqual(
            [],
            check_deploy_safety.check_terraform_text(read(MAIN), read(VARIABLES)),
        )

    def test_budget_alert_resource_is_required(self):
        text = read(MAIN).replace(
            'resource "azurerm_consumption_budget_subscription" "main"',
            'resource "azurerm_consumption_budget_subscription" "other"',
            1,
        )
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("budget" in error.lower() for error in errors), errors)

    def test_budget_alert_uses_subscription_resource_id(self):
        text = read(MAIN).replace(
            'subscription_id = "/subscriptions/${var.subscription_id}"',
            "subscription_id = var.subscription_id",
            1,
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("subscriptions" in error for error in errors), errors)

    def test_budget_alert_needs_the_configured_email_recipient(self):
        text = read(MAIN).replace(
            "contact_emails = [var.budget_alert_email]",
            "contact_emails = []",
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("budget_alert_email" in error for error in errors), errors)

    def test_budget_alert_email_variable_cannot_have_a_default(self):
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

    def test_budget_alert_ignores_monthly_start_date_drift(self):
        text = read(MAIN).replace(
            "ignore_changes = [time_period]",
            "ignore_changes = []",
            1,
        )
        self.assertNotEqual(text, read(MAIN))
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("ignore_changes" in error for error in errors), errors)

    def test_resource_group_lock_is_required(self):
        text = read(MAIN).replace(
            'lock_level = "CanNotDelete"',
            'lock_level = "ReadOnly"',
            1,
        )
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(any("CanNotDelete" in error for error in errors), errors)

    def test_resource_group_lock_is_protected_from_destroy(self):
        text = remove_lifecycle(read(MAIN), "azurerm_management_lock", "resource_group")
        errors = check_deploy_safety.check_terraform_text(text, read(VARIABLES))
        self.assertTrue(
            any("prevent_destroy" in error and "lock" in error.lower() for error in errors),
            errors,
        )

    def test_data_services_prevent_destroy(self):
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

    def test_commented_prevent_destroy_does_not_count(self):
        text = read(MAIN)
        start = text.index('resource "azurerm_storage_account" "main"')
        value = text.index("prevent_destroy = true", start)
        mutated = text[:value] + "# " + text[value:]
        errors = check_deploy_safety.check_terraform_text(mutated, read(VARIABLES))
        self.assertTrue(
            any("azurerm_storage_account" in error and "prevent_destroy" in error for error in errors),
            errors,
        )


class BootstrapSafetyTest(unittest.TestCase):
    def test_current_bootstrap_passes(self):
        self.assertEqual([], check_deploy_safety.check_bootstrap_text(read(BOOTSTRAP)))

    def test_bootstrap_requires_budget_alert_email(self):
        text = read(BOOTSTRAP).replace("require BUDGET_ALERT_EMAIL", ":")
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("BUDGET_ALERT_EMAIL" in error for error in errors), errors
        )

    def test_bootstrap_sets_budget_and_cost_variables(self):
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

    def test_bootstrap_locks_the_state_resource_group(self):
        text = read(BOOTSTRAP).replace("az lock create", "az group show")
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(
            any("lock" in error.lower() and "state" in error.lower() for error in errors),
            errors,
        )

    def test_bootstrap_state_lock_is_can_not_delete(self):
        text = read(BOOTSTRAP).replace(
            "--lock-type CanNotDelete",
            "--lock-type ReadOnly",
        )
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("CanNotDelete" in error for error in errors), errors)

    def test_bootstrap_checks_existing_state_lock(self):
        text = read(BOOTSTRAP).replace("az lock show", "az lock list")
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("az lock show" in error for error in errors), errors)

    def test_bootstrap_protects_state_blob_history(self):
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

    def test_bootstrap_never_deletes_the_state_lock(self):
        text = read(BOOTSTRAP) + "\naz lock delete --name stratum-state-protect --resource-group \"$STATE_RESOURCE_GROUP\"\n"
        errors = check_deploy_safety.check_bootstrap_text(text)
        self.assertTrue(any("lock delete" in error for error in errors), errors)


class BootstrapExecutionTest(unittest.TestCase):
    def run_bootstrap(self, lock_level=None):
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
  "storage account"*) exit 0 ;;
  "storage container"*) exit 0 ;;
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
            gh_script = bin_dir / "gh"
            gh_script.write_text(
                """#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
exit 0
"""
            )
            gh_script.chmod(0o755)
            env = os.environ.copy()
            env.pop("FAKE_LOCK_LEVEL", None)
            env.update(
                {
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "FAKE_AZ_LOG": str(az_log),
                    "FAKE_GH_LOG": str(gh_log),
                    "SUBSCRIPTION_ID": "00000000-0000-0000-0000-000000000000",
                    "GITHUB_REPOSITORY": "salmanprottoy/stratum",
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

    def test_bootstrap_creates_missing_state_lock_and_blob_protection(self):
        result, az_log, gh_log = self.run_bootstrap()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("lock create --name stratum-state-protect", az_log)
        self.assertIn("--lock-type CanNotDelete", az_log)
        self.assertIn("storage account blob-service-properties update", az_log)
        self.assertIn("--enable-versioning true", az_log)
        self.assertIn("--enable-delete-retention true", az_log)
        self.assertNotIn("lock delete", az_log)
        self.assertIn("variable set BUDGET_ALERT_EMAIL", gh_log)

    def test_bootstrap_reuses_existing_can_not_delete_lock(self):
        result, az_log, _ = self.run_bootstrap(lock_level="CanNotDelete")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("lock create", az_log)

    def test_bootstrap_rejects_weaker_existing_state_lock(self):
        result, az_log, _ = self.run_bootstrap(lock_level="ReadOnly")
        self.assertNotEqual(0, result.returncode)
        self.assertIn("expected CanNotDelete", result.stderr)
        self.assertNotIn("lock create", az_log)


class WorkflowSafetyTest(unittest.TestCase):
    def test_current_workflow_passes(self):
        self.assertEqual([], check_deploy_safety.check_workflow_text(read(WORKFLOW)))

    def test_workflow_passes_budget_inputs_to_terraform(self):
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

    def test_workflow_preflight_requires_budget_alert_email(self):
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

    def test_workflow_has_post_deploy_smoke(self):
        text = read(WORKFLOW).replace(
            "      - name: Post-deploy smoke\n",
            "      - name: Other smoke\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("Post-deploy smoke" in error for error in errors), errors
        )

    def test_post_deploy_smoke_has_an_id(self):
        text = read(WORKFLOW).replace("        id: smoke\n", "")
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(any("id: smoke" in error for error in errors), errors)

    def test_workflow_exports_the_rollback_target(self):
        text = read(WORKFLOW).replace(
            'echo "APP_ROLLBACK_REVISION=uninstall" >> "$GITHUB_ENV"',
            "true",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("GITHUB_ENV" in error or "APP_ROLLBACK_REVISION" in error for error in errors),
            errors,
        )

    def test_workflow_has_rollback_on_smoke_failure(self):
        text = read(WORKFLOW).replace(
            "      - name: Roll back on smoke failure\n",
            "      - name: Other failure step\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("Roll back on smoke failure" in error for error in errors), errors
        )

    def test_rollback_on_smoke_failure_is_gated_to_smoke(self):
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

    def test_rollback_on_smoke_failure_uses_verified_target_or_uninstall(self):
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

    def test_post_deploy_smoke_runs_the_smoke_script(self):
        text = read(WORKFLOW).replace(
            "bash scripts/smoke.sh",
            "true",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("smoke.sh" in error for error in errors), errors
        )

    def test_post_deploy_smoke_uses_port_forwards_and_cleans_up(self):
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

    def test_post_deploy_smoke_uses_the_seed_key_secret(self):
        text = read(WORKFLOW).replace(
            "API_KEY: ${{ secrets.SEED_API_KEY }}",
            "API_KEY: dev-key-stratum",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("SEED_API_KEY" in error for error in errors), errors
        )

    def test_workflow_has_rollback_check(self):
        text = read(WORKFLOW).replace(
            "      - name: Check rollback path\n",
            "      - name: Other check\n",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("Check rollback path" in error for error in errors), errors
        )

    def test_rollback_check_validates_histories_with_the_script(self):
        text = read(WORKFLOW).replace(
            "scripts/ci/check_helm_rollback.py",
            "scripts/ci/other.py",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("check_helm_rollback.py" in error for error in errors), errors
        )

    def test_rollback_check_verifies_previous_manifests(self):
        text = read(WORKFLOW).replace(
            'helm get manifest "$RELEASE_NAME" -n "$NAMESPACE" --revision "$APP_ROLLBACK_REVISION"',
            'helm status "$RELEASE_NAME" -n "$NAMESPACE"',
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("helm get manifest" in error for error in errors), errors
        )

    def test_rollback_check_uses_release_variables(self):
        text = read(WORKFLOW).replace(
            '--release "$RELEASE_NAME"',
            "--release stratum",
        )
        errors = check_deploy_safety.check_workflow_text(text)
        self.assertTrue(
            any("RELEASE_NAME" in error for error in errors), errors
        )

    def test_rollback_and_smoke_run_after_the_chart_deploy(self):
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

    def test_repo_checks_pass(self):
        self.assertEqual([], check_deploy_safety.check_repo(REPO))

    def test_missing_files_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_deploy_safety.check_repo(Path(tmp))
        self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main()
