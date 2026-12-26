import unittest
from pathlib import Path
from typing import Optional

import check_private_access

REPO = Path(__file__).resolve().parents[2]
MAIN = REPO / "infra/terraform/azure/main.tf"
VARIABLES = REPO / "infra/terraform/azure/variables.tf"
OUTPUTS = REPO / "infra/terraform/azure/outputs.tf"
VERSIONS = REPO / "infra/terraform/azure/versions.tf"
WORKFLOW = REPO / ".github/workflows/deploy.yml"
RUNBOOK = REPO / "docs/deploy/aks-servicebus-runbook.md"
DEPLOY_DOC = REPO / "docs/deploy/github-oidc-deploy.md"


def read(path: Path) -> str:
    return path.read_text()


def replace_once(text: str, old: str, new: str) -> str:
    if old not in text:
        raise AssertionError(f"fixture text not found: {old!r}")
    changed = text.replace(old, new, 1)
    if changed == text:
        raise AssertionError(f"fixture mutation made no change: {old!r}")
    return changed


def replace_in_block(text: str, header: str, old: str, new: str) -> str:
    start = text.index(header)
    end = text.index("\n}\n", start) + 3
    block = text[start:end]
    if old not in block:
        raise AssertionError(f"fixture text not found in block {header!r}: {old!r}")
    changed = block.replace(old, new, 1)
    if changed == block:
        raise AssertionError(f"fixture mutation made no change in block {header!r}: {old!r}")
    return text[:start] + changed + text[end:]


def swap_step_before(text: str, step: str, before: str) -> str:
    start = text.index(f"      - name: {step}\n")
    end = text.find("\n      - ", start + 1)
    if end == -1:
        end = len(text)
    block = text[start:end]
    without = text[:start] + text[end + 1 :]
    target = without.index(f"      - name: {before}\n")
    return without[:target] + block + "\n" + without[target:]


class TerraformPrivateAccessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.main = read(MAIN)
        self.variables = read(VARIABLES)
        self.outputs = read(OUTPUTS)

    def errors(
        self,
        *,
        main: Optional[str] = None,
        variables: Optional[str] = None,
        outputs: Optional[str] = None,
    ):
        return check_private_access.check_terraform_text(
            self.main if main is None else main,
            self.variables if variables is None else variables,
            self.outputs if outputs is None else outputs,
        )

    def assert_error(self, errors, *needles: str) -> None:
        self.assertTrue(
            any(all(needle in error for needle in needles) for error in errors),
            errors,
        )

    def test_current_terraform_passes(self) -> None:
        self.assertEqual([], self.errors())

    def test_current_versions_pass(self) -> None:
        self.assertEqual([], check_private_access.check_versions_text(read(VERSIONS)))

    def test_edge_diagnostics_are_opt_in_by_default(self) -> None:
        header = 'variable "enable_edge_diagnostics" {'
        self.assertIn(header, self.variables)
        variables = replace_in_block(
            self.variables, header, "default     = false", "default     = true"
        )
        self.assert_error(
            self.errors(variables=variables), "enable_edge_diagnostics", "opt-in"
        )

    def test_edge_diagnostics_validate_retention_and_quota(self) -> None:
        retention_header = 'variable "edge_diagnostics_retention_days" {'
        quota_header = 'variable "edge_diagnostics_daily_quota_gb" {'
        self.assertIn(retention_header, self.variables)
        self.assertIn(quota_header, self.variables)
        retention = replace_in_block(
            self.variables,
            retention_header,
            "var.edge_diagnostics_retention_days >= 30",
            "var.edge_diagnostics_retention_days >= 0",
        )
        self.assert_error(
            self.errors(variables=retention), "edge_diagnostics_retention_days", "30"
        )
        quota = replace_in_block(
            self.variables,
            quota_header,
            "var.edge_diagnostics_daily_quota_gb == -1",
            "var.edge_diagnostics_daily_quota_gb == -2",
        )
        self.assert_error(
            self.errors(variables=quota), "edge_diagnostics_daily_quota_gb"
        )

    def test_edge_diagnostics_gate_resources_on_opt_in(self) -> None:
        for header in (
            'resource "azurerm_log_analytics_workspace" "edge" {',
            'resource "azurerm_monitor_diagnostic_setting" "edge" {',
        ):
            with self.subTest(resource=header):
                start = self.main.index(header)
                end = self.main.index("\n}\n", start) + 3
                block = self.main[start:end]
                count_line = next(
                    (
                        line
                        for line in block.splitlines()
                        if line.strip().startswith("count")
                        and "var.enable_edge_diagnostics" in line
                    ),
                    None,
                )
                self.assertIsNotNone(count_line, block)
                changed = block.replace(count_line, "  count = 1", 1)
                main = self.main[:start] + changed + self.main[end:]
                self.assert_error(
                    self.errors(main=main), "enable_edge_diagnostics", "count"
                )

    def test_edge_diagnostics_workspace_and_agc_categories(self) -> None:
        header = 'resource "azurerm_monitor_diagnostic_setting" "edge" {'
        self.assertIn(header, self.main)
        missing_firewall = replace_in_block(
            self.main,
            header,
            'category = "TrafficControllerFirewallLog"',
            'category = "OtherLog"',
        )
        self.assert_error(
            self.errors(main=missing_firewall),
            "TrafficControllerFirewallLog",
        )
        missing_access = replace_in_block(
            self.main,
            header,
            'category = "TrafficControllerAccessLog"',
            'category = "OtherLog"',
        )
        self.assert_error(
            self.errors(main=missing_access), "TrafficControllerAccessLog"
        )
        wrong_target = replace_in_block(
            self.main,
            header,
            "target_resource_id             = azurerm_application_load_balancer.main.id",
            "target_resource_id             = azurerm_web_application_firewall_policy.main.id",
        )
        self.assert_error(self.errors(main=wrong_target), "WAF")

    def test_edge_diagnostics_expose_workspace_outputs(self) -> None:
        for output in (
            "edge_diagnostics_workspace_id",
            "edge_diagnostics_workspace_name",
        ):
            with self.subTest(output=output):
                header = f'output "{output}" {{'
                self.assertIn(header, self.outputs)
                outputs = replace_once(self.outputs, header, f'output "{output}_old" {{')
                self.assert_error(self.errors(outputs=outputs), output)


    def test_versions_require_azurerm_with_agc_support(self) -> None:
        text = read(VERSIONS).replace(
            'version = ">= 4.39.0, < 5.0.0"', 'version = "~> 4.0"'
        )
        errors = check_private_access.check_versions_text(text)
        self.assert_error(errors, "azurerm", "4.39.0")

    def test_versions_require_azapi_for_arm_container(self) -> None:
        text = read(VERSIONS).replace(
            'version = ">= 2.0.0, < 3.0.0"', 'version = "~> 1.0"'
        )
        errors = check_private_access.check_versions_text(text)
        self.assert_error(errors, "azapi", "2.0.0")

    def test_versions_ignore_commented_constraints(self) -> None:
        cases = (
            (
                'version = ">= 4.39.0, < 5.0.0"',
                'version = "~> 4.0"\n      # version = ">= 4.39.0, < 5.0.0"',
                ("azurerm", "4.39.0"),
            ),
            (
                'version = ">= 2.0.0, < 3.0.0"',
                'version = "~> 1.0"\n      /* version = ">= 2.0.0, < 3.0.0" */',
                ("azapi", "2.0.0"),
            ),
        )
        for old, new, needles in cases:
            with self.subTest(needles=needles):
                text = replace_once(read(VERSIONS), old, new)
                self.assert_error(
                    check_private_access.check_versions_text(text), *needles
                )

    def test_aks_uses_created_subnet(self) -> None:
        main = replace_once(
            self.main,
            "vnet_subnet_id = azurerm_subnet.aks.id\n",
            "",
        )
        self.assert_error(self.errors(main=main), "AKS", "vnet_subnet_id")

    def test_aks_network_profile_enforces_network_policy(self) -> None:
        mutations = (
            ('network_plugin = "azure"', 'network_plugin = "kubenet"'),
            ('network_policy = "azure"', 'network_policy = "none"'),
            ('    network_policy = "azure"\n', ""),
        )
        for old, new in mutations:
            with self.subTest(old=old):
                main = replace_once(self.main, old, new)
                self.assert_error(self.errors(main=main), "network_profile")

    def test_agc_subnet_is_delegated(self) -> None:
        main = replace_once(
            self.main,
            '"Microsoft.ServiceNetworking/trafficControllers"',
            '"Microsoft.Network/virtualNetworks"',
        )
        self.assert_error(self.errors(main=main), "AGC subnet", "ServiceNetworking")

    def test_postgres_subnet_is_delegated(self) -> None:
        main = replace_once(
            self.main,
            '"Microsoft.DBforPostgreSQL/flexibleServers"',
            '"Microsoft.Network/virtualNetworks"',
        )
        self.assert_error(self.errors(main=main), "PostgreSQL subnet", "DBforPostgreSQL")

    def test_subnet_cidrs_must_not_overlap(self) -> None:
        main = replace_once(
            self.main,
            '"10.20.16.0/24"',
            '"10.20.0.0/24"',
        )
        self.assert_error(self.errors(main=main), "overlap")

    def test_agc_subnet_cidr_must_be_inside_vnet(self) -> None:
        main = replace_once(
            self.main,
            '"10.20.16.0/24"',
            '"10.99.16.0/24"',
        )
        self.assert_error(self.errors(main=main), "inside", "VNet")

    def test_agc_waf_is_prevention(self) -> None:
        main = replace_once(self.main, '"Prevention"', '"Detection"')
        self.assert_error(self.errors(main=main), "WAF", "Prevention")

    def test_agc_waf_uses_supported_rule_set(self) -> None:
        main = replace_once(self.main, 'version = "2.1"', 'version = "2.2"')
        self.assert_error(self.errors(main=main), "WAF", "2.1")

    def test_agc_waf_rejects_crs_rule_set(self) -> None:
        main = replace_once(
            self.main,
            'type    = "Microsoft_DefaultRuleSet"',
            'type    = "Microsoft_DefaultRuleSet"\n      # "Microsoft_DefaultRuleSet"',
        )
        main = replace_once(
            main,
            'version = "2.1"',
            'version = "2.1"\n    }\n    managed_rule_set {\n      type    = "OWASP"\n      version = "3.2"',
        )
        self.assert_error(self.errors(main=main), "WAF", "DefaultRuleSet")

    def test_agc_waf_file_upload_limit_covers_app_upload(self) -> None:
        main = replace_once(
            self.main,
            "file_upload_limit_in_mb          = 40",
            "file_upload_limit_in_mb          = 20",
        )
        self.assert_error(self.errors(main=main), "WAF", "file upload")

    def test_agc_waf_has_ip_allowlist_custom_rule(self) -> None:
        main = replace_once(
            self.main,
            'variable_name = "RemoteAddr"',
            'variable_name = "RequestUri"',
        )
        self.assert_error(self.errors(main=main), "WAF", "RemoteAddr")

    def test_agc_waf_allowlist_for_each_branches_are_not_reversed(self) -> None:
        main = replace_once(
            self.main,
            "for_each = length(var.waf_allowed_ip_cidrs) > 0 ? [1] : []",
            "for_each = length(var.waf_allowed_ip_cidrs) > 0 ? [] : [1]",
        )
        self.assert_error(self.errors(main=main), "WAF", "for_each")

    def test_agc_waf_allowlist_exempts_acme_http01_challenge(self) -> None:
        mutations = (
            (
                'variable_name = "RequestUri"',
                'variable_name = "RequestMethod"',
            ),
            (
                'operator           = "BeginsWith"',
                'operator           = "Equal"',
            ),
            (
                'operator           = "BeginsWith"\n        negation_condition = true',
                'operator           = "BeginsWith"\n        negation_condition = false',
            ),
            ('"/.well-known/acme-challenge/"', '"/"'),
        )
        for old, new in mutations:
            with self.subTest(old=old):
                main = replace_once(self.main, old, new)
                self.assert_error(
                    self.errors(main=main), "WAF", "acme-challenge"
                )

    def test_agc_security_policy_binds_waf(self) -> None:
        main = replace_once(
            self.main,
            'resource "azurerm_application_load_balancer_security_policy" "main"',
            'resource "azurerm_application_load_balancer_security_policy" "old"',
        )
        self.assert_error(self.errors(main=main), "security policy")

    def test_alb_identity_federated_subject(self) -> None:
        main = replace_once(
            self.main,
            "system:serviceaccount:azure-alb-system:alb-controller-sa",
            "system:serviceaccount:default:alb-controller-sa",
        )
        self.assert_error(self.errors(main=main), "ALB", "federated")

    def test_alb_identity_roles(self) -> None:
        mutations = (
            (
                "Reader",
                "azurerm_kubernetes_cluster.main.node_resource_group_id",
                "ALB node",
            ),
            (
                "AppGw for Containers Configuration Manager",
                "azurerm_resource_group.main.id",
                "ALB configuration",
            ),
            (
                "Network Contributor",
                "azurerm_subnet.agc.id",
                "ALB subnet",
            ),
        )
        for role, scope, label in mutations:
            with self.subTest(role=role):
                main = replace_once(
                    self.main,
                    f'role_definition_name = "{role}"',
                    'role_definition_name = "Reader"'
                    if role != "Reader"
                    else 'role_definition_name = "Contributor"',
                )
                errors = self.errors(main=main)
                self.assert_error(errors, label)

    def test_alb_role_assignments_use_alb_identity(self) -> None:
        for key, label in (
            ("alb_node_reader", "ALB node"),
            ("alb_config_manager", "ALB configuration"),
            ("alb_subnet_network", "ALB subnet"),
        ):
            with self.subTest(key=key):
                header = f'resource "azurerm_role_assignment" "{key}"'
                start = self.main.index(header)
                end = self.main.index("\n}\n", start) + 3
                block = self.main[start:end]
                mutated = replace_once(
                    block,
                    "principal_id         = azurerm_user_assigned_identity.alb.principal_id",
                    "principal_id         = azurerm_user_assigned_identity.api.principal_id",
                )
                main = self.main[:start] + mutated + self.main[end:]
                self.assert_error(self.errors(main=main), label)

    def test_postgres_is_private_with_ha(self) -> None:
        mutations = (
            (
                "public_network_access_enabled = false",
                "public_network_access_enabled = true",
                "PostgreSQL public network access",
            ),
            (
                "delegated_subnet_id           = azurerm_subnet.postgres.id",
                "",
                "PostgreSQL delegated subnet",
            ),
            (
                "private_dns_zone_id           = azurerm_private_dns_zone.postgres.id",
                "",
                "PostgreSQL private DNS",
            ),
            ('mode                      = "ZoneRedundant"', 'mode                      = "SameZone"', "PostgreSQL high availability"),
            (
                "auto_grow_enabled             = true",
                "auto_grow_enabled             = false",
                "PostgreSQL storage auto-grow",
            ),
        )
        for old, new, label in mutations:
            with self.subTest(label=label):
                main = replace_once(self.main, old, new)
                self.assert_error(self.errors(main=main), label)

    def test_postgres_tier_default_is_general_purpose(self) -> None:
        variables = replace_once(
            self.variables,
            'default     = "GP_Standard_D2ds_v5"',
            'default     = "B_Standard_B1ms"',
        )
        self.assert_error(self.errors(variables=variables), "postgres_sku_name", "General Purpose")

    def test_postgres_tier_validation_rejects_burstable(self) -> None:
        variables = replace_once(
            self.variables,
            'condition     = startswith(var.postgres_sku_name, "GP_") || startswith(var.postgres_sku_name, "MO_")',
            "condition     = true",
        )
        self.assert_error(self.errors(variables=variables), "postgres_sku_name", "validation")

    def test_postgres_zones_must_differ(self) -> None:
        main = replace_once(
            self.main,
            "condition     = var.postgres_primary_zone != var.postgres_standby_zone",
            "condition     = true",
        )
        self.assert_error(self.errors(main=main), "PostgreSQL", "zone")

    def test_postgres_zone_defaults_are_distinct(self) -> None:
        variables = replace_once(
            self.variables,
            'default     = "2"',
            'default     = "1"',
        )
        self.assert_error(self.errors(variables=variables), "postgres_standby_zone")

    def test_postgres_backup_retention_validation(self) -> None:
        variables = replace_once(
            self.variables,
            "condition     = var.postgres_backup_retention_days >= 7 && var.postgres_backup_retention_days <= 35",
            "condition     = var.postgres_backup_retention_days >= 0",
        )
        self.assert_error(self.errors(variables=variables), "postgres_backup_retention_days", "validation")

    def test_postgres_private_dns_zone_name_suffix(self) -> None:
        main = replace_once(
            self.main,
            '"${local.base}.private.postgres.database.azure.com"',
            '"postgres.database.azure.com"',
        )
        self.assert_error(self.errors(main=main), "PostgreSQL private DNS zone")

    def test_postgres_private_dns_zone_cannot_match_server(self) -> None:
        main = replace_once(
            self.main,
            '"${local.base}.private.postgres.database.azure.com"',
            '"pg-${local.base}.postgres.database.azure.com"',
        )
        self.assert_error(self.errors(main=main), "PostgreSQL private DNS zone")

    def test_postgres_private_dns_link_before_server(self) -> None:
        main = replace_once(
            self.main,
            "depends_on = [azurerm_private_dns_zone_virtual_network_link.postgres]",
            "",
        )
        self.assert_error(self.errors(main=main), "PostgreSQL", "depends_on")

    def test_postgres_requires_secure_transport(self) -> None:
        main = replace_once(self.main, 'value     = "ON"', 'value     = "OFF"')
        self.assert_error(self.errors(main=main), "require_secure_transport", "ON")

    def test_postgres_firewall_rule_is_forbidden(self) -> None:
        main = self.main + """

resource "azurerm_postgresql_flexible_server_firewall_rule" "azure_services" {
  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.main.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}
"""
        self.assert_error(self.errors(main=main), "firewall")

    def test_storage_public_access_and_shared_key_disabled(self) -> None:
        for old, new, label in (
            (
                "shared_access_key_enabled       = false",
                "shared_access_key_enabled       = true",
                "shared-key",
            ),
            (
                "public_network_access_enabled   = false",
                "public_network_access_enabled   = true",
                "public network access",
            ),
        ):
            with self.subTest(label=label):
                main = replace_once(self.main, old, new)
                self.assert_error(self.errors(main=main), "storage", label)

    def test_storage_requires_versioning_and_retention(self) -> None:
        mutations = (
            ("versioning_enabled = true", "versioning_enabled = false", "versioning"),
            ("delete_retention_policy", "missing_delete_retention", "delete_retention_policy"),
            (
                "container_delete_retention_policy",
                "missing_container_delete_retention",
                "container_delete_retention_policy",
            ),
        )
        for old, new, label in mutations:
            with self.subTest(label=label):
                self.assertIn(old, self.main)
                main = replace_once(self.main, old, new)
                self.assert_error(self.errors(main=main), "storage", label)

    def test_keda_has_servicebus_data_owner_role(self) -> None:
        self.assertIn('resource "azurerm_role_assignment" "keda_owner"', self.main)
        main = replace_once(
            self.main,
            'resource "azurerm_role_assignment" "keda_owner"',
            'resource "azurerm_role_assignment" "keda_owner_removed"',
        )
        self.assert_error(self.errors(main=main), "Data Owner")

    def test_postgresql_enables_pgbouncer(self) -> None:
        self.assertIn('name      = "pgbouncer.enabled"', self.main)
        main = replace_once(
            self.main,
            'name      = "pgbouncer.enabled"',
            'name      = "pgbouncer.disabled"',
        )
        self.assert_error(self.errors(main=main), "pgbouncer")

    def test_storage_container_uses_arm_resource_not_data_plane(self) -> None:
        main = replace_once(
            self.main,
            'resource "azapi_resource" "documents_container"',
            'resource "azapi_resource" "documents_container_removed"',
        )
        self.assert_error(self.errors(main=main), "azapi_resource.documents_container")

    def test_storage_container_arm_resource_is_private(self) -> None:
        mutations = (
            (
                'publicAccess = "None"',
                'publicAccess = "Blob"',
                "publicAccess",
            ),
            (
                'name      = "documents"',
                'name      = "other"',
                "documents",
            ),
            (
                'parent_id = "${azurerm_storage_account.main.id}/blobServices/default"',
                'parent_id = "${azurerm_storage_account.main.id}/blobServices/other"',
                "parent_id",
            ),
        )
        for old, new, label in mutations:
            with self.subTest(label=label):
                main = replace_once(self.main, old, new)
                self.assert_error(self.errors(main=main), "container", label)

    def test_azurerm_storage_container_is_rejected(self) -> None:
        main = self.main + """
resource "azurerm_storage_container" "documents" {
  name                  = "documents"
  storage_account_id    = azurerm_storage_account.main.id
  container_access_type = "private"
}
"""
        self.assert_error(self.errors(main=main), "azurerm_storage_container", "data plane")

    def test_blob_private_endpoint_and_dns(self) -> None:
        mutations = (
            (
                'subresource_names              = ["blob"]',
                'subresource_names              = ["file"]',
                "private endpoint",
            ),
            (
                "subnet_id           = azurerm_subnet.private_endpoints.id",
                "subnet_id           = azurerm_subnet.aks.id",
                "private endpoint subnet",
            ),
            (
                'name                = "privatelink.blob.core.windows.net"',
                'name                = "privatelink.file.core.windows.net"',
                "Blob private DNS zone",
            ),
            (
                "private_dns_zone_name = azurerm_private_dns_zone.blob.name",
                "private_dns_zone_name = azurerm_private_dns_zone.postgres.name",
                "Blob private DNS link",
            ),
        )
        for old, new, label in mutations:
            with self.subTest(label=label):
                main = replace_once(self.main, old, new)
                self.assert_error(self.errors(main=main), label)

    def test_required_outputs_exist(self) -> None:
        for name in (
            "agc_id",
            "agc_frontend_name",
            "agc_frontend_fqdn",
            "agc_subnet_prefix",
            "waf_policy_id",
            "alb_controller_identity_client_id",
            "postgres_private_dns_zone",
            "vnet_name",
            "vnet_address_space",
        ):
            with self.subTest(name=name):
                outputs = replace_once(
                    self.outputs,
                    f'output "{name}"',
                    f'output "{name}_removed"',
                )
                errors = self.errors(outputs=outputs)
                self.assertTrue(
                    any(f"output {name}" in error for error in errors), errors
                )

    def test_agc_frontend_output_maps_to_frontend_fqdn(self) -> None:
        outputs = replace_once(
            self.outputs,
            "value = azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name",
            "value = azurerm_application_load_balancer_frontend.main.name",
        )
        self.assert_error(self.errors(outputs=outputs), "agc_frontend_fqdn")

    def test_output_values_must_use_expected_reference(self) -> None:
        for name, expected in check_private_access.REQUIRED_OUTPUTS.items():
            with self.subTest(name=name):
                outputs = replace_once(
                    self.outputs,
                    f"value = {expected}",
                    'value = "wrong.example.com"',
                )
                self.assert_error(self.errors(outputs=outputs), name)

    def test_output_value_ignores_expression_in_description(self) -> None:
        outputs = replace_once(
            self.outputs,
            'output "agc_frontend_fqdn" {\n  value = azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name\n}',
            'output "agc_frontend_fqdn" {\n  description = "azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name"\n  value = "wrong.example.com"\n}',
        )
        self.assert_error(self.errors(outputs=outputs), "agc_frontend_fqdn")

    def test_output_value_rejects_quoted_reference(self) -> None:
        outputs = replace_once(
            self.outputs,
            "value = azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name",
            'value = "azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name"',
        )
        self.assert_error(self.errors(outputs=outputs), "agc_frontend_fqdn")


class WorkflowEdgeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workflow = read(WORKFLOW)

    def errors(self, text: Optional[str] = None):
        return check_private_access.check_workflow_text(
            self.workflow if text is None else text
        )

    def assert_error(self, errors, *needles: str) -> None:
        self.assertTrue(
            any(all(needle in error for needle in needles) for error in errors),
            errors,
        )

    def test_current_workflow_passes(self) -> None:
        self.assertEqual([], self.errors())

    def test_workflow_wires_edge_diagnostics_opt_in(self) -> None:
        lines = (
            (
                "      TF_VAR_enable_edge_diagnostics: ${{ vars.ENABLE_EDGE_DIAGNOSTICS || 'false' }}\n",
                "ENABLE_EDGE_DIAGNOSTICS",
            ),
            (
                "      TF_VAR_edge_diagnostics_retention_days: ${{ vars.EDGE_DIAGNOSTICS_RETENTION_DAYS || '30' }}\n",
                "EDGE_DIAGNOSTICS_RETENTION_DAYS",
            ),
            (
                "      TF_VAR_edge_diagnostics_daily_quota_gb: ${{ vars.EDGE_DIAGNOSTICS_DAILY_QUOTA_GB || '1' }}\n",
                "EDGE_DIAGNOSTICS_DAILY_QUOTA_GB",
            ),
        )
        for line, variable in lines:
            with self.subTest(variable=variable):
                self.assertIn(line, self.workflow)
                errors = self.errors(replace_once(self.workflow, line, ""))
                self.assert_error(errors, variable)

    def test_workflow_requires_ingress_variables(self) -> None:
        for name in ("API_HOSTNAME", "ACME_EMAIL"):
            with self.subTest(name=name):
                text = replace_once(
                    self.workflow,
                    f"      {name}: ${{{{ vars.{name} }}}}\n",
                    "",
                )
                self.assert_error(self.errors(text), name, "vars.")

    def test_preflight_requires_ingress_variables(self) -> None:
        for name in ("API_HOSTNAME", "ACME_EMAIL"):
            with self.subTest(name=name):
                text = replace_once(
                    self.workflow,
                    f"            {name} ",
                    "            ",
                )
                self.assert_error(self.errors(text), name, "preflight")

    def test_preflight_validates_hostname_and_email(self) -> None:
        hostname_guard = (
            '          if [[ ! "$API_HOSTNAME" =~ '
            '^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]{2,63}$ ]]; then\n'
        )
        email_guard = (
            '          if [[ ! "$ACME_EMAIL" =~ '
            '^[^@[:space:]]+@[^@[:space:]]+\\.[^@[:space:]]+$ ]]; then\n'
        )
        for guard, name in (
            (hostname_guard, "API_HOSTNAME"),
            (email_guard, "ACME_EMAIL"),
        ):
            with self.subTest(name=name):
                self.assertIn(guard, self.workflow)
                errors = self.errors(replace_once(self.workflow, guard, ""))
                self.assert_error(errors, name, "preflight")

    def test_alb_controller_is_pinned(self) -> None:
        for old, new in (
            ("--version 1.13.1", "--version latest"),
            (
                "--set albController.installGatewayApiCRDs=true",
                "--set albController.installGatewayApiCRDs=false",
            ),
            (
                '--set albController.podIdentity.clientID="$ALB_CLIENT_ID"',
                "--set albController.podIdentity.clientID=static",
            ),
        ):
            with self.subTest(old=old):
                errors = self.errors(replace_once(self.workflow, old, new))
                self.assert_error(errors, "ALB Controller")

    def test_cert_manager_is_pinned_with_gateway_api(self) -> None:
        for old, new in (
            ("--version v1.19.3", "--version v1.20.0"),
            ("--set config.enableGatewayAPI=true", "--set config.enableGatewayAPI=false"),
            ("--set crds.enabled=true", "--set crds.enabled=false"),
        ):
            with self.subTest(old=old):
                errors = self.errors(replace_once(self.workflow, old, new))
                self.assert_error(errors, "cert-manager")

    def test_edge_controllers_install_after_aks_and_before_app(self) -> None:
        text = swap_step_before(
            self.workflow, "Install cert-manager", "Install AGC ALB Controller"
        )
        self.assert_error(
            self.errors(text), "cert-manager", "ALB Controller"
        )

    def test_reads_edge_outputs(self) -> None:
        for output, variable in (
            ("alb_controller_identity_client_id", "ALB_CLIENT_ID"),
            ("agc_frontend_fqdn", "AGC_FRONTEND_FQDN"),
        ):
            with self.subTest(output=output):
                line = (
                    f'            echo "{variable}=$(terraform output -raw {output})"\n'
                )
                self.assertIn(line, self.workflow)
                errors = self.errors(replace_once(self.workflow, line, ""))
                self.assert_error(errors, variable)

    def test_workflow_verifies_ingress_objects(self) -> None:
        for resource in (
            "gateway",
            "httproute",
            "certificate",
            "issuer",
            "webapplicationfirewallpolicy.alb.networking.azure.io",
        ):
            with self.subTest(resource=resource):
                line = (
                    f'          kubectl -n "$NAMESPACE" get {resource} '
                    "--request-timeout=30s\n"
                )
                self.assertIn(line, self.workflow)
                errors = self.errors(replace_once(self.workflow, line, ""))
                self.assert_error(errors, "Verify ingress", resource)

    def test_workflow_verifies_ingress_ready_conditions(self) -> None:
        for needle in (
            "Programmed=True",
            "Ready=True",
            "Accepted=True",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.workflow)
                errors = self.errors(self.workflow.replace(needle, "False"))
                self.assert_error(errors, "Verify ingress", needle)
        bad = replace_once(
            self.workflow,
            '--timeout=300s;',
            '--timeout=300s --request-timeout=30s;',
        )
        self.assert_error(
            self.errors(bad), "Verify ingress", "request-timeout"
        )


def split_section_41(runbook: str):
    start = runbook.index("### 4.1 ")
    end = runbook.index("\n## ", start)
    return runbook[:start], runbook[start:end], runbook[end:]


class PrivateAccessDocsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.runbook = read(RUNBOOK)
        self.deploy = read(DEPLOY_DOC)

    def assert_error(self, errors, *needles: str) -> None:
        self.assertTrue(
            any(all(needle in error for needle in needles) for error in errors),
            errors,
        )

    def test_current_docs_pass(self) -> None:
        self.assertEqual(
            [],
            check_private_access.check_docs_text(self.runbook, self.deploy),
        )

    def test_docs_require_container_state_migration(self) -> None:
        for fragment in (
            "terraform state rm azurerm_storage_container.documents",
            "terraform import -var-file=deploy.local.tfvars azapi_resource.documents_container",
        ):
            with self.subTest(fragment=fragment):
                runbook = replace_once(self.runbook, fragment, "")
                errors = check_private_access.check_docs_text(
                    runbook, self.deploy
                )
                self.assert_error(errors, "container state migration")

    def test_docs_require_var_file_for_container_import(self) -> None:
        runbook = replace_once(
            self.runbook,
            "terraform import -var-file=deploy.local.tfvars azapi_resource.documents_container",
            "terraform import azapi_resource.documents_container",
        )
        errors = check_private_access.check_docs_text(runbook, self.deploy)
        self.assert_error(errors, "container state migration")

    def test_docs_require_postgresql_migration_prerequisite(self) -> None:
        for fragment in (
            "PostgreSQL replacement",
            "pg_dump --format=custom",
            "pg_restore --no-owner --no-acl",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, self.runbook)
                runbook = self.runbook.replace(fragment, "")
                errors = check_private_access.check_docs_text(
                    runbook, self.deploy
                )
                self.assert_error(errors, "PostgreSQL migration")

    def test_docs_require_keda_pause_in_postgresql_cutover(self) -> None:
        fragment = "autoscaling.keda.sh/paused=true"
        head, section, tail = split_section_41(self.runbook)
        self.assertIn(fragment, section)
        runbook = head + section.replace(fragment, "", 1) + tail
        self.assertIn(fragment, tail)
        errors = check_private_access.check_docs_text(runbook, self.deploy)
        self.assert_error(errors, "KEDA")

    def test_docs_require_verified_queue_freeze_before_dump(self) -> None:
        for fragment in ("Wait at least 5 minutes", "activeMessageCount"):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, self.runbook)
                runbook = self.runbook.replace(fragment, "")
                errors = check_private_access.check_docs_text(
                    runbook, self.deploy
                )
                self.assert_error(errors, "Service Bus queue")

    def test_docs_require_relock_for_stopped_cutover(self) -> None:
        fragment = "az lock create"
        self.assertIn(fragment, self.runbook)
        runbook = self.runbook.replace(fragment, "")
        errors = check_private_access.check_docs_text(runbook, self.deploy)
        self.assert_error(errors, "resource group lock")

    def test_docs_require_old_aks_acrpull_assignment_retirement(self) -> None:
        fragment = "azurerm_role_assignment.aks_acr_pull"
        self.assertIn(fragment, self.runbook)
        runbook = self.runbook.replace(fragment, "")
        errors = check_private_access.check_docs_text(runbook, self.deploy)
        self.assert_error(errors, "AcrPull")

    def test_docs_reconcile_existing_deployment_name_gate(self) -> None:
        self.assertIn("name-availability gate", self.runbook)
        runbook = self.runbook.replace("name-availability gate", "name check")
        self.assertNotEqual(self.runbook, runbook)
        errors = check_private_access.check_docs_text(runbook, self.deploy)
        self.assert_error(errors, "name-availability")

    def test_docs_public_edge_uses_healthz_not_readyz(self) -> None:
        runbook = replace_once(
            self.runbook,
            "https://$API_HOSTNAME/healthz",
            "https://$API_HOSTNAME/readyz",
        )
        errors = check_private_access.check_docs_text(runbook, self.deploy)
        self.assert_error(errors, "/healthz", "/readyz")

    def test_docs_describe_opt_in_edge_diagnostics(self) -> None:
        for fragment in (
            "enable_edge_diagnostics",
            "TrafficControllerAccessLog",
            "TrafficControllerFirewallLog",
            "alertmanager.webhook.url",
        ):
            for label, text in (("runbook", self.runbook), ("deploy guide", self.deploy)):
                with self.subTest(fragment=fragment, label=label):
                    self.assertIn(fragment, text)
                    runbook = text if label == "runbook" else self.runbook
                    deploy = text if label == "deploy guide" else self.deploy
                    if label == "runbook":
                        runbook = runbook.replace(fragment, "")
                    else:
                        deploy = deploy.replace(fragment, "")
                    errors = check_private_access.check_docs_text(runbook, deploy)
                    self.assert_error(errors, fragment)
        self.assertIn("ALERT_WEBHOOK_URL", self.deploy)
        errors = check_private_access.check_docs_text(
            self.runbook, self.deploy.replace("ALERT_WEBHOOK_URL", "")
        )
        self.assert_error(errors, "ALERT_WEBHOOK_URL")


if __name__ == "__main__":
    unittest.main()
