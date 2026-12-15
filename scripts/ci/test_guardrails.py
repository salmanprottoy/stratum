import tempfile
import unittest
from pathlib import Path

import check_aks_render
import check_terraform_policy

REPO = Path(__file__).resolve().parents[2]

BASE_VALUES = """\
database:
  url: ""

embedding:
  provider: openai
  apiKey: ""

llm:
  provider: openai
  apiKey: ""

seed:
  enabled: true
  tenantSlug: demo
  apiKey: ""
"""

BASE_RENDER = """\
apiVersion: v1
kind: ServiceAccount
metadata:
  name: stratum-stratum-api
  annotations:
    azure.workload.identity/client-id: "api-id"
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: stratum-stratum-worker
  annotations:
    azure.workload.identity/client-id: "worker-id"
---
apiVersion: v1
kind: Secret
metadata:
  name: stratum-stratum-env
stringData:
  DATABASE_URL: "postgres://user:pass@db:5432/stratum"
  STORAGE_CONNECTION_STRING: ""
  EMBEDDING_API_KEY: ""
  LLM_API_KEY: ""
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stratum-stratum-api
spec:
  replicas: 2
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      containers:
        - name: api
          securityContext:
            runAsUser: 65532
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stratum-stratum-relay
spec:
  replicas: 1
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      containers:
        - name: relay
          securityContext:
            runAsUser: 65532
        - name: sweeper
          securityContext:
            runAsUser: 10001
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: stratum-stratum-worker
spec:
  replicas: 0
  template:
    metadata:
      labels:
        azure.workload.identity/use: "true"
    spec:
      containers:
        - name: worker
          securityContext:
            runAsUser: 10001
---
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata:
  name: stratum-stratum-worker
spec:
  minReplicaCount: 0
  triggers:
    - type: azure-servicebus
      metadata:
        namespace: "stratum-sb"
        queueName: "documents"
---
apiVersion: keda.sh/v1alpha1
kind: TriggerAuthentication
metadata:
  name: stratum-stratum-keda-auth
spec:
  podIdentity:
    provider: azure-workload
    identityId: keda-id
---
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-stratum-migrate
spec:
  template:
    spec:
      containers:
        - name: migrate
          env:
            - name: DATABASE_URL
              value: "postgres://user:pass@db:5432/stratum"
          securityContext:
            runAsUser: 65532
---
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-stratum-seed
spec:
  template:
    spec:
      containers:
        - name: seed
          command: ["/seed", "-slug", "demo", "-key", ""]
          securityContext:
            runAsUser: 65532
"""


class AksRenderCheckTest(unittest.TestCase):
    def test_current_render_and_values_pass(self):
        self.assertEqual(
            [], check_aks_render.check_aks_render(BASE_RENDER, BASE_VALUES)
        )

    def test_ingress_is_rejected(self):
        render = BASE_RENDER + """\
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: stratum-stratum-api
"""
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("Ingress" in error for error in errors), errors)

    def test_missing_seed_job_is_rejected(self):
        render = BASE_RENDER.replace(
            """\
apiVersion: batch/v1
kind: Job
metadata:
  name: stratum-stratum-seed
""",
            """\
apiVersion: v1
kind: ConfigMap
metadata:
  name: stratum-stratum-seed
""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("seed Job" in error for error in errors), errors)

    def test_migrate_database_url_must_come_from_values(self):
        render = BASE_RENDER.replace(
            """\
            - name: DATABASE_URL
              value: "postgres://user:pass@db:5432/stratum"
          securityContext:
            runAsUser: 65532""",
            """\
            - name: DATABASE_URL
              valueFrom:
                secretKeyRef:
                  name: stratum-stratum-env
                  key: DATABASE_URL
          securityContext:
            runAsUser: 65532""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("migrate" in error and "DATABASE_URL" in error for error in errors),
            errors,
        )

    def test_worker_numeric_uid_is_enforced(self):
        render = BASE_RENDER.replace(
            """\
        - name: worker
          securityContext:
            runAsUser: 10001""",
            """\
        - name: worker
          securityContext:
            runAsUser: 65532""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("worker" in error and "runAsUser" in error for error in errors),
            errors,
        )

    def test_worker_replicas_must_start_at_zero(self):
        render = BASE_RENDER.replace(
            """\
  name: stratum-stratum-worker
spec:
  replicas: 0""",
            """\
  name: stratum-stratum-worker
spec:
  replicas: 1""",
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("replicas" in error for error in errors), errors)

    def test_scaledobject_min_replicas_must_be_zero(self):
        render = BASE_RENDER.replace("minReplicaCount: 0", "minReplicaCount: 1")
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("minReplicaCount" in error for error in errors), errors)

    def test_scaledobject_namespace_must_be_short_name(self):
        render = BASE_RENDER.replace(
            '        namespace: "stratum-sb"',
            '        namespace: "stratum-sb.servicebus.windows.net"',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("short name" in error for error in errors), errors)

    def test_servicebus_connection_string_is_rejected(self):
        render = BASE_RENDER.replace(
            '  LLM_API_KEY: ""',
            '  LLM_API_KEY: ""\n  SERVICEBUS_CONNECTION_STRING: "Endpoint=example"',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("SERVICEBUS_CONNECTION_STRING" in error for error in errors), errors
        )

    def test_committed_provider_keys_must_stay_empty(self):
        render = BASE_RENDER.replace(
            '  EMBEDDING_API_KEY: ""', '  EMBEDDING_API_KEY: "sk-real"'
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("EMBEDDING_API_KEY" in error for error in errors), errors
        )

    def test_seed_key_must_stay_empty(self):
        render = BASE_RENDER.replace(
            'command: ["/seed", "-slug", "demo", "-key", ""]',
            'command: ["/seed", "-slug", "demo", "-key", "dev-key-stratum"]',
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(any("seed" in error for error in errors), errors)

    def test_values_need_seed_block_and_key_placeholders(self):
        values = BASE_VALUES.replace(
            """\
seed:
  enabled: true
  tenantSlug: demo
  apiKey: ""
""",
            "",
        )
        errors = check_aks_render.check_aks_values(values)
        self.assertTrue(any("seed block" in error for error in errors), errors)

        values = BASE_VALUES.replace(
            'embedding:\n  provider: openai\n  apiKey: ""',
            "embedding:\n  provider: openai",
        )
        errors = check_aks_render.check_aks_values(values)
        self.assertTrue(
            any("embedding.apiKey" in error for error in errors), errors
        )

    def test_workload_identity_label_is_required(self):
        render = BASE_RENDER.replace(
            '      labels:\n        azure.workload.identity/use: "true"',
            "      labels:\n        app: stratum",
            1,
        )
        errors = check_aks_render.check_aks_render(render, BASE_VALUES)
        self.assertTrue(
            any("workload identity" in error.lower() for error in errors), errors
        )


class TerraformPolicyTest(unittest.TestCase):
    def test_current_terraform_config_passes(self):
        self.assertEqual(
            [], check_terraform_policy.scan_directory(REPO / "infra/terraform/azure")
        )

    def test_forbidden_authorization_rule_fails(self):
        errors = check_terraform_policy.scan_text(
            'resource "azurerm_servicebus_queue_authorization_rule" "documents" {}\n'
        )
        self.assertTrue(errors)
        self.assertIn("authorization_rule", errors[0])

    def test_forbidden_sas_resource_fails(self):
        for line in (
            'resource "azurerm_storage_account_sas" "documents" {}',
            'data "azurerm_storage_account_sas" "documents" {}',
        ):
            errors = check_terraform_policy.scan_text(line)
            self.assertTrue(errors, line)
            self.assertIn("_sas", errors[0])

    def test_forbidden_storage_account_key_fails(self):
        errors = check_terraform_policy.scan_text(
            'resource "azurerm_storage_account_key" "documents" {}\n'
        )
        self.assertTrue(errors)
        self.assertIn("storage_account_key", errors[0])

    def test_comments_and_benign_resources_pass(self):
        text = """\
# resource "azurerm_servicebus_namespace_authorization_rule" "old" {}
resource "azurerm_servicebus_namespace" "main" {}
resource "azurerm_servicebus_queue" "documents" {}
resource "azurerm_storage_account" "main" {}
"""
        self.assertEqual([], check_terraform_policy.scan_text(text))

    def test_directory_scan_reports_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.tf"
            path.write_text(
                'resource "azurerm_servicebus_namespace_authorization_rule" "x" {}\n'
            )
            errors = check_terraform_policy.scan_directory(tmp)
            self.assertEqual(1, len(errors), errors)
            self.assertIn("bad.tf", errors[0])


if __name__ == "__main__":
    unittest.main()
