import unittest
from pathlib import Path

import check_deploy_workflow

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github/workflows/deploy.yml"
BOOTSTRAP = REPO / "scripts/ci/bootstrap_azure_oidc.sh"
VERSIONS = REPO / "infra/terraform/azure/versions.tf"
MAIN = REPO / "infra/terraform/azure/main.tf"
OUTPUTS = REPO / "infra/terraform/azure/outputs.tf"


def read(path: Path) -> str:
    return path.read_text()


class DeployWorkflowTest(unittest.TestCase):
    def mutate(self, old: str, new: str) -> str:
        original = read(WORKFLOW)
        text = original.replace(old, new, 1)
        self.assertNotEqual(original, text, f"fixture text not found: {old!r}")
        return text

    def test_current_workflow_passes(self) -> None:
        self.assertEqual([], check_deploy_workflow.check_workflow_text(read(WORKFLOW)))

    def test_workflow_rejects_push_trigger(self) -> None:
        text = self.mutate(
            "  workflow_dispatch:\n",
            "  push:\n    branches: [main]\n  workflow_dispatch:\n",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("workflow_dispatch" in error for error in errors), errors)

    def test_workflow_rejects_pull_request_trigger(self) -> None:
        text = self.mutate(
            "  workflow_dispatch:\n",
            "  pull_request:\n  workflow_dispatch:\n",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("pull_request" in error for error in errors), errors)

    def test_workflow_requires_id_token_write(self) -> None:
        text = self.mutate("id-token: write", "id-token: read")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("id-token" in error for error in errors), errors)

    def test_workflow_requires_oidc_environment(self) -> None:
        text = self.mutate('ARM_USE_OIDC: "true"', 'ARM_USE_OIDC: "false"')
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("ARM_USE_OIDC" in error for error in errors), errors)

    def test_workflow_requires_pinned_azure_login(self) -> None:
        text = self.mutate(
            "uses: azure/login@a641126d1b8aa4d1fa005f4f92df94a3a4c4c906 # v3",
            "uses: azure/login@v2",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("azure/login" in error for error in errors), errors)

    def test_workflow_requires_kubelogin_install(self) -> None:
        text = self.mutate("az aks install-cli", "az aks show")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("kubelogin" in error for error in errors), errors)

    def test_workflow_requires_kubelogin_azurecli(self) -> None:
        text = self.mutate(
            "kubelogin convert-kubeconfig -l azurecli",
            "kubelogin convert-kubeconfig -l devicecode",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("kubelogin" in error for error in errors), errors)

    def test_workflow_persists_kubelogin_path(self) -> None:
        text = self.mutate(
            'echo "$HOME/.local/bin" >> "$GITHUB_PATH"',
            ":",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("GITHUB_PATH" in error for error in errors), errors)

    def test_workflow_rejects_static_credentials(self) -> None:
        text = read(WORKFLOW) + "\n      creds: ${{ secrets.AZURE_CREDENTIALS }}\n"
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("creds" in error for error in errors), errors)

    def test_workflow_requires_environment(self) -> None:
        text = self.mutate("name: aks", "name: production")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("environment" in error for error in errors), errors)

    def test_workflow_requires_main_guard(self) -> None:
        text = self.mutate(
            "github.ref == 'refs/heads/main'",
            "github.ref == 'refs/heads/dev'",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("main" in error for error in errors), errors)

    def test_workflow_requires_non_cancelling_concurrency(self) -> None:
        text = self.mutate("cancel-in-progress: false", "cancel-in-progress: true")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("cancel-in-progress" in error for error in errors), errors)

    def test_workflow_requires_remote_backend_config(self) -> None:
        text = self.mutate(
            '            -backend-config="resource_group_name=$TF_STATE_RESOURCE_GROUP" \\\n',
            "",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("backend-config" in error for error in errors), errors)

    def test_workflow_requires_saved_plan_apply(self) -> None:
        text = self.mutate('"$RUNNER_TEMP/stratum.tfplan"', "-auto-approve")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("stratum.tfplan" in error for error in errors), errors)

    def test_workflow_requires_apply_of_saved_plan(self) -> None:
        text = self.mutate(
            'terraform apply -input=false -lock-timeout=5m "$RUNNER_TEMP/stratum.tfplan"',
            "terraform apply -auto-approve",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("terraform apply" in error for error in errors), errors)

    def test_workflow_requires_destructive_plan_guard(self) -> None:
        original = read(WORKFLOW)
        start = original.index("      - name: Check Terraform plan for destructive changes\n")
        end = original.index("      - name: Terraform apply\n")
        text = original[:start] + original[end:]
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("destructive-plan guard" in error for error in errors), errors
        )

    def test_workflow_requires_plan_guard_to_inspect_saved_plan(self) -> None:
        text = self.mutate(
            'terraform show -json "$RUNNER_TEMP/stratum.tfplan"',
            'cat "$RUNNER_TEMP/stratum.tfplan"',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("destructive-plan guard" in error for error in errors), errors
        )

    def test_workflow_requires_live_plan_guard_invocation(self) -> None:
        text = self.mutate(
            '          python3 "$GITHUB_WORKSPACE/scripts/ci/check_terraform_plan.py" "$RUNNER_TEMP/stratum-plan.json"',
            '          # python3 "$GITHUB_WORKSPACE/scripts/ci/check_terraform_plan.py" "$RUNNER_TEMP/stratum-plan.json"',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any(
                "destructive-plan guard" in error and "check_terraform_plan.py" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_requires_executable_plan_show(self) -> None:
        text = self.mutate(
            '          terraform show -json "$RUNNER_TEMP/stratum.tfplan" > "$RUNNER_TEMP/stratum-plan.json"',
            '          # terraform show -json "$RUNNER_TEMP/stratum.tfplan" > "$RUNNER_TEMP/stratum-plan.json"',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any(
                "destructive-plan guard" in error and "terraform show -json" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_rejects_suppressed_plan_guard_failure(self) -> None:
        text = self.mutate(
            '          python3 "$GITHUB_WORKSPACE/scripts/ci/check_terraform_plan.py" "$RUNNER_TEMP/stratum-plan.json"',
            '          python3 "$GITHUB_WORKSPACE/scripts/ci/check_terraform_plan.py" "$RUNNER_TEMP/stratum-plan.json" || true',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any(
                "destructive-plan guard" in error and "check_terraform_plan.py" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_rejects_suppressed_plan_show_failure(self) -> None:
        text = self.mutate(
            '          terraform show -json "$RUNNER_TEMP/stratum.tfplan" > "$RUNNER_TEMP/stratum-plan.json"',
            '          terraform show -json "$RUNNER_TEMP/stratum.tfplan" > "$RUNNER_TEMP/stratum-plan.json" || true',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any(
                "destructive-plan guard" in error and "terraform show -json" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_requires_plan_guard_error_exit(self) -> None:
        original = read(WORKFLOW)
        start = original.index(
            "      - name: Check Terraform plan for destructive changes\n"
        )
        end = original.index("      - name: Terraform apply\n")
        block = original[start:end]
        text = original[:start] + block.replace(
            "          set -euo pipefail\n", ""
        ) + original[end:]
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any(
                "destructive-plan guard" in error and "set -euo pipefail" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_rejects_plan_guard_errexit_disable(self) -> None:
        line = (
            '          terraform show -json "$RUNNER_TEMP/stratum.tfplan" '
            '> "$RUNNER_TEMP/stratum-plan.json"\n'
        )
        text = self.mutate(line, "          set +e\n" + line)
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("destructive-plan guard" in error for error in errors), errors
        )

    def test_workflow_rejects_plan_guard_wrapped_in_dead_code(self) -> None:
        line = (
            '          python3 "$GITHUB_WORKSPACE/scripts/ci/check_terraform_plan.py" '
            '"$RUNNER_TEMP/stratum-plan.json"\n'
        )
        text = self.mutate(
            line,
            "          if false; then\n"
            "            python3 \"$GITHUB_WORKSPACE/scripts/ci/check_terraform_plan.py\" "
            "\"$RUNNER_TEMP/stratum-plan.json\"\n"
            "          fi\n",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("destructive-plan guard" in error for error in errors), errors
        )

    def test_workflow_rejects_plan_guard_step_condition(self) -> None:
        text = self.mutate(
            "      - name: Check Terraform plan for destructive changes\n",
            "      - name: Check Terraform plan for destructive changes\n"
            "        if: false\n",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("step condition" in error for error in errors), errors
        )

    def test_workflow_rejects_auto_approve_apply(self) -> None:
        text = self.mutate(
            "terraform apply -input=false",
            "terraform apply -auto-approve -input=false",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("-auto-approve" in error for error in errors), errors)

    def test_workflow_requires_linux_amd64_images(self) -> None:
        text = self.mutate("--platform linux/amd64", "--platform linux/arm64")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("linux/amd64" in error for error in errors), errors)

    def test_workflow_requires_commit_image_tag(self) -> None:
        text = self.mutate(
            'docker push "$ACR_LOGIN_SERVER/stratum/ingest-api:$IMAGE_TAG"',
            'docker push "$ACR_LOGIN_SERVER/stratum/ingest-api:latest"',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("latest" in error or "IMAGE_TAG" in error for error in errors), errors)

    def test_workflow_requires_keda_version(self) -> None:
        text = self.mutate("--version 2.21.1", "--version latest")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("2.21.1" in error for error in errors), errors)

    def test_workflow_requires_atomic_helm_release(self) -> None:
        text = self.mutate("--atomic", "--wait")
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("atomic" in error for error in errors), errors)

    def test_workflow_requires_render_script(self) -> None:
        text = self.mutate(
            "scripts/ci/render_aks_values.py",
            "scripts/ci/other.py",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("render_aks_values" in error for error in errors), errors)

    def test_workflow_requires_pinned_terraform_version(self) -> None:
        text = self.mutate(
            'cat "$GITHUB_WORKSPACE/.terraform-version"',
            "echo 1.5.7",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any(".terraform-version" in error for error in errors), errors)

    def test_workflow_rejects_secret_echo(self) -> None:
        text = read(WORKFLOW) + '\n      run: echo "$POSTGRES_ADMIN_PASSWORD"\n'
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("secret" in error.lower() for error in errors), errors)

    def test_workflow_rejects_write_all(self) -> None:
        text = read(WORKFLOW) + "\npermissions: write-all\n"
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("write-all" in error for error in errors), errors)

    def test_workflow_rejects_floating_action_refs(self) -> None:
        text = read(WORKFLOW) + "\n      - uses: actions/checkout@main\n"
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("floating" in error for error in errors), errors)

    def test_workflow_requires_sha_pinned_actions(self) -> None:
        text = read(WORKFLOW) + "\n      - uses: actions/checkout@v4\n"
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("commit SHA" in error for error in errors), errors)

    def test_workflow_requires_observability_deploy(self):
        text = self.mutate(
            "      - name: Deploy observability stack\n",
            "      - name: Deploy other stack\n",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("observability" in error.lower() for error in errors), errors
        )

    def test_workflow_validates_webhook_url_in_preflight(self):
        old = 'if [ -n "${ALERT_WEBHOOK_URL:-}" ] && [[ ! "$ALERT_WEBHOOK_URL" =~ ^https://[^[:space:]]+$ ]]; then'
        errors = check_deploy_workflow.check_workflow_text(
            self.mutate(old, "if false; then")
        )
        self.assertTrue(
            any(
                "preflight" in error and "ALERT_WEBHOOK_URL" in error
                for error in errors
            ),
            errors,
        )

    def test_workflow_requires_alertmanager_webhook_opt_in(self):
        cases = (
            (
                "          ALERT_WEBHOOK_URL: ${{ secrets.ALERT_WEBHOOK_URL }}\n",
                "",
                "ALERT_WEBHOOK_URL",
            ),
            (
                'if [[ ! "$ALERT_WEBHOOK_URL" =~ ^https://[^[:space:]]+$ ]]; then',
                "if false; then",
                "https",
            ),
            (
                'config = {"alertmanager": {"webhook": {"url": url}}}',
                "config = {}",
                "alertmanager",
            ),
            (
                '--values "$webhook_file"',
                "",
                "webhook_file",
            ),
        )
        for old, new, needle in cases:
            with self.subTest(needle=needle):
                errors = check_deploy_workflow.check_workflow_text(
                    self.mutate(old, new)
                )
                self.assertTrue(
                    any(needle in error for error in errors), errors
                )

    def test_workflow_requires_observability_atomic_release(self):
        text = self.mutate(
            """\
            --namespace observability \\
            --create-namespace \\
            --set apps.namespace="$NAMESPACE" \\
            --set apps.releaseName="$RELEASE_NAME" \\
            --atomic \\
""",
            """\
            --namespace observability \\
            --create-namespace \\
            --set apps.namespace="$NAMESPACE" \\
            --set apps.releaseName="$RELEASE_NAME" \\
            --wait \\
""",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("atomic" in error for error in errors), errors)

    def test_workflow_deploys_observability_before_app(self):
        text = read(WORKFLOW)
        start = text.find("      - name: Deploy observability stack")
        app = text.find('helm upgrade --install "$RELEASE_NAME" infra/helm/stratum')
        self.assertNotEqual(-1, start, "observability step is missing")
        self.assertLess(start, app, "observability must deploy before the app chart")

    def test_workflow_requires_observability_verification(self):
        text = self.mutate(
            "      - name: Verify observability\n",
            "      - name: Verify other\n",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("Verify observability" in error for error in errors), errors
        )

    def test_workflow_requires_release_aware_target_check(self):
        text = self.mutate(
            '--release "$RELEASE_NAME" \\\n            --api-replicas',
            "--release stratum \\\n            --api-replicas",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("RELEASE_NAME" in error for error in errors), errors)

    def test_workflow_requires_target_checker(self):
        text = self.mutate(
            "scripts/ci/check_prometheus_targets.py",
            "scripts/ci/other_targets.py",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(
            any("check_prometheus_targets.py" in error for error in errors), errors
        )

    def test_workflow_checks_all_replica_counts(self):
        text = self.mutate(
            '--api-replicas "$API_REPLICAS"',
            '--api-replicas "1"',
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("API_REPLICAS" in error for error in errors), errors)

    def test_workflow_sets_target_request_timeout(self):
        text = self.mutate(
            "--request-timeout 5",
            "--request-timeout 60",
        )
        errors = check_deploy_workflow.check_workflow_text(text)
        self.assertTrue(any("--request-timeout 5" in error for error in errors), errors)


class BootstrapTest(unittest.TestCase):
    def mutate(self, old: str, new: str) -> str:
        original = read(BOOTSTRAP)
        text = original.replace(old, new, 1)
        self.assertNotEqual(original, text, f"fixture text not found: {old!r}")
        return text

    def test_current_bootstrap_passes(self) -> None:
        self.assertEqual([], check_deploy_workflow.check_bootstrap_text(read(BOOTSTRAP)))

    def test_bootstrap_uses_environment_subject(self) -> None:
        text = self.mutate(
            "environment:${GITHUB_ENVIRONMENT}",
            "ref:refs/heads/main",
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("environment" in error for error in errors), errors)

    def test_bootstrap_rejects_static_credentials(self) -> None:
        text = read(BOOTSTRAP) + "\naz ad app credential reset --id \"$APP_ID\"\n"
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("credential" in error for error in errors), errors)

    def test_bootstrap_disables_shared_key(self) -> None:
        text = self.mutate(
            "--allow-shared-key-access false",
            "--allow-shared-key-access true",
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("shared-key" in error for error in errors), errors)

    def test_bootstrap_grants_state_role(self) -> None:
        text = self.mutate(
            "Storage Blob Data Contributor",
            "Storage Blob Data Reader",
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("Storage Blob Data Contributor" in error for error in errors), errors)

    def test_bootstrap_sets_github_variables(self) -> None:
        text = self.mutate(
            "gh variable set AZURE_CLIENT_ID",
            "echo AZURE_CLIENT_ID",
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("gh variable set" in error for error in errors), errors)

    def test_bootstrap_disables_blob_public_access(self) -> None:
        text = read(BOOTSTRAP).replace(
            "--allow-blob-public-access false",
            "--allow-blob-public-access true",
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("public access" in error for error in errors), errors)

    def test_bootstrap_makes_existing_container_private(self) -> None:
        text = self.mutate(
            "az storage container set-permission",
            "az storage container list",
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("set-permission" in error for error in errors), errors)

    def test_bootstrap_does_not_select_app_by_display_name(self) -> None:
        text = read(BOOTSTRAP) + (
            '\nAPP_ID="$(az ad app list --display-name "$APP_NAME" '
            '--query "[0].appId" -o tsv)"\n'
        )
        errors = check_deploy_workflow.check_bootstrap_text(text)
        self.assertTrue(any("display name" in error for error in errors), errors)

    def test_bootstrap_configures_optional_aks_environment_settings(self) -> None:
        for marker in (
            "API_HOSTNAME",
            "ACME_EMAIL",
            "ENABLE_EDGE_DIAGNOSTICS",
            "ALERT_WEBHOOK_URL",
        ):
            with self.subTest(marker=marker):
                text = read(BOOTSTRAP).replace(marker, "REMOVED_MARKER")
                errors = check_deploy_workflow.check_bootstrap_text(text)
                self.assertTrue(
                    any(marker in error for error in errors), (marker, errors)
                )


class TerraformDeployTest(unittest.TestCase):
    def test_backend_uses_entra_auth(self) -> None:
        self.assertEqual(
            [], check_deploy_workflow.check_terraform_backend_text(read(VERSIONS))
        )
        text = read(VERSIONS).replace("use_azuread_auth = true", "use_azuread_auth = false")
        errors = check_deploy_workflow.check_terraform_backend_text(text)
        self.assertTrue(any("use_azuread_auth" in error for error in errors), errors)

    def test_deploy_roles_are_granted(self) -> None:
        self.assertEqual(
            [], check_deploy_workflow.check_terraform_deploy_roles_text(read(MAIN))
        )
        for old, new, expected in (
            ('role_definition_name = "AcrPush"', 'role_definition_name = "AcrPull"', "AcrPush"),
            (
                'role_definition_name = "Azure Kubernetes Service RBAC Cluster Admin"',
                'role_definition_name = "Azure Kubernetes Service RBAC Reader"',
                "Cluster Admin",
            ),
            ("var.deploy_principal_id", "var.subscription_id", "deploy_principal_id"),
        ):
            text = read(MAIN).replace(old, new)
            self.assertNotEqual(text, read(MAIN), old)
            errors = check_deploy_workflow.check_terraform_deploy_roles_text(text)
            self.assertTrue(any(expected in error for error in errors), errors)

    def test_outputs_support_the_workflow(self) -> None:
        self.assertEqual(
            [], check_deploy_workflow.check_terraform_outputs_text(read(OUTPUTS))
        )
        text = read(OUTPUTS).replace('output "acr_name"', 'output "registry_name"', 1)
        errors = check_deploy_workflow.check_terraform_outputs_text(text)
        self.assertTrue(any("acr_name" in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
