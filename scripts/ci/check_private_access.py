#!/usr/bin/env python3
"""Static guardrails for safe external access and private data access (ticket 41).

The checks run without Azure credentials. They require the AGC/WAF edge
resources, ALB controller identity and RBAC, private Blob access, private
PostgreSQL access with a reviewed tier and zone layout, and the pinned edge
controller installs in the deploy workflow.
"""

from __future__ import annotations

import argparse
import ipaddress
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

from check_deploy_safety import (
    _blocks,
    _child_blocks,
    _find_step,
    _has_line,
    _resource_blocks,
    _step_code,
    _strip_hcl,
    _variable_blocks,
)

REPO = Path(__file__).resolve().parents[2]
MAIN = Path("infra/terraform/azure/main.tf")
VARIABLES = Path("infra/terraform/azure/variables.tf")
OUTPUTS = Path("infra/terraform/azure/outputs.tf")
VERSIONS = Path("infra/terraform/azure/versions.tf")
WORKFLOW = Path(".github/workflows/deploy.yml")
RUNBOOK = Path("docs/deploy/aks-servicebus-runbook.md")
DEPLOY_DOC = Path("docs/deploy/github-oidc-deploy.md")

EDGE_DIAGNOSTIC_CATEGORIES = (
    "TrafficControllerAccessLog",
    "TrafficControllerFirewallLog",
)
AZURERM_CONSTRAINT = ">= 4.39.0, < 5.0.0"
AZAPI_CONSTRAINT = ">= 2.0.0, < 3.0.0"
LOCAL_PREFIX_RE = re.compile(
    r'(?m)^\s*([a-z_]+)\s*=\s*"([0-9.]+/[0-9]+)"\s*$'
)
OUTPUT_RE = re.compile(r'(?m)^\s*output\s+"([^"]+)"\s*\{')

REQUIRED_LOCALS = (
    "vnet_address_space",
    "aks_subnet_prefix",
    "agc_subnet_prefix",
    "private_endpoint_subnet_prefix",
    "postgres_subnet_prefix",
)

REQUIRED_OUTPUTS = {
    "vnet_name": "azurerm_virtual_network.main.name",
    "vnet_address_space": "azurerm_virtual_network.main.address_space",
    "agc_id": "azurerm_application_load_balancer.main.id",
    "agc_frontend_name": "azurerm_application_load_balancer_frontend.main.name",
    "agc_frontend_fqdn": "azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name",
    "agc_subnet_prefix": "local.agc_subnet_prefix",
    "waf_policy_id": "azurerm_web_application_firewall_policy.main.id",
    "alb_controller_identity_client_id": "azurerm_user_assigned_identity.alb.client_id",
    "postgres_private_dns_zone": "azurerm_private_dns_zone.postgres.name",
}


def _default_string(body: str) -> Optional[str]:
    match = re.search(r'(?m)^\s*default\s*=\s*"([^"]*)"\s*$', body)
    return match.group(1) if match else None


def _default_number(body: str) -> Optional[int]:
    match = re.search(r"(?m)^\s*default\s*=\s*(\d+)\s*$", body)
    return int(match.group(1)) if match else None


def _delegation_valid(block: str, service: str) -> bool:
    for delegation in _child_blocks(block, "delegation"):
        for service_delegation in _child_blocks(delegation, "service_delegation"):
            if _has_line(service_delegation, "name", f'"{service}"') and (
                "Microsoft.Network/virtualNetworks/subnets/join/action"
                in service_delegation
            ):
                return True
    return False


def _require_line(
    errors: List[str],
    body: Optional[str],
    name: str,
    value_pattern: str,
    message: str,
) -> None:
    if body is None or not _has_line(body, name, value_pattern):
        errors.append(message)


def _check_subnet(
    resources: Dict[str, str],
    errors: List[str],
    key: str,
    prefix_local: str,
    label: str,
    delegation: Optional[str],
) -> None:
    block = resources.get(key)
    if block is None:
        errors.append(f"terraform: {label} subnet resource {key} is required")
        return
    _require_line(
        errors,
        block,
        "address_prefixes",
        rf"\[local\.{prefix_local}\]",
        f"terraform: {label} subnet must use address_prefixes = [local.{prefix_local}]",
    )
    if not _has_line(block, "virtual_network_name", r"azurerm_virtual_network\.main\.name"):
        errors.append(
            f"terraform: {label} subnet must attach to azurerm_virtual_network.main.name"
        )
    if delegation is not None and not _delegation_valid(block, delegation):
        errors.append(
            f"terraform: {label} subnet must be delegated to {delegation} with join/action"
        )


def _check_network(
    main_text: str, resources: Dict[str, str], errors: List[str]
) -> None:
    prefixes = dict(LOCAL_PREFIX_RE.findall(main_text))
    networks = {}
    for name in REQUIRED_LOCALS:
        cidr = prefixes.get(name)
        if cidr is None:
            errors.append(f"terraform: local {name} CIDR is required")
            continue
        try:
            networks[name] = ipaddress.ip_network(cidr, strict=True)
        except ValueError:
            errors.append(f"terraform: local {name} must be a valid CIDR, got {cidr!r}")

    vnet = networks.get("vnet_address_space")
    if vnet is not None:
        for name, network in networks.items():
            if name == "vnet_address_space":
                continue
            if not network.subnet_of(vnet):
                errors.append(
                    f"terraform: subnet {name} CIDR {network} must be inside the VNet address space {vnet}"
                )
    names = [name for name in REQUIRED_LOCALS if name != "vnet_address_space"]
    for index, first in enumerate(names):
        if first not in networks:
            continue
        for second in names[index + 1 :]:
            if second in networks and networks[first].overlaps(networks[second]):
                errors.append(
                    "terraform: subnet CIDRs overlap: "
                    f"{first} {networks[first]} and {second} {networks[second]}"
                )

    vnet_block = resources.get("azurerm_virtual_network.main")
    if vnet_block is None:
        errors.append("terraform: azurerm_virtual_network.main is required")
    else:
        _require_line(
            errors,
            vnet_block,
            "address_space",
            r"\[local\.vnet_address_space\]",
            "terraform: VNet must use address_space = [local.vnet_address_space]",
        )

    _check_subnet(resources, errors, "azurerm_subnet.aks", "aks_subnet_prefix", "AKS", None)
    _check_subnet(
        resources,
        errors,
        "azurerm_subnet.agc",
        "agc_subnet_prefix",
        "AGC",
        "Microsoft.ServiceNetworking/trafficControllers",
    )
    _check_subnet(
        resources,
        errors,
        "azurerm_subnet.private_endpoints",
        "private_endpoint_subnet_prefix",
        "private endpoint",
        None,
    )
    _check_subnet(
        resources,
        errors,
        "azurerm_subnet.postgres",
        "postgres_subnet_prefix",
        "PostgreSQL",
        "Microsoft.DBforPostgreSQL/flexibleServers",
    )

    aks = resources.get("azurerm_kubernetes_cluster.main")
    if aks is None:
        errors.append("terraform: azurerm_kubernetes_cluster.main is required")
    else:
        node_pools = _child_blocks(aks, "default_node_pool")
        if not any(
            _has_line(pool, "vnet_subnet_id", r"azurerm_subnet\.aks\.id")
            for pool in node_pools
        ):
            errors.append(
                "terraform: AKS default node pool must use vnet_subnet_id = azurerm_subnet.aks.id"
            )
        network_profiles = _child_blocks(aks, "network_profile")
        if not any(
            _has_line(profile, "network_plugin", r'"azure"')
            and _has_line(profile, "network_policy", r'"(?:azure|calico)"')
            for profile in network_profiles
        ):
            errors.append(
                'terraform: AKS network_profile must use network_plugin = "azure" '
                "and a NetworkPolicy engine (network_policy = \"azure\" or "
                '"calico") so the API NetworkPolicy is enforced and AGC can reach Pod IPs'
            )


def _check_agc(resources: Dict[str, str], errors: List[str]) -> None:
    alb = resources.get("azurerm_application_load_balancer.main")
    if alb is None:
        errors.append("terraform: AGC Application Load Balancer resource is required")
    else:
        _require_line(
            errors,
            alb,
            "name",
            r'"alb-\$\{local\.base\}"',
            "terraform: AGC Application Load Balancer must be named alb-${local.base}",
        )

    association = resources.get("azurerm_application_load_balancer_subnet_association.main")
    if association is None:
        errors.append("terraform: AGC subnet association resource is required")
    else:
        _require_line(
            errors,
            association,
            "subnet_id",
            r"azurerm_subnet\.agc\.id",
            "terraform: AGC subnet association must use subnet_id = azurerm_subnet.agc.id",
        )
        _require_line(
            errors,
            association,
            "application_load_balancer_id",
            r"azurerm_application_load_balancer\.main\.id",
            "terraform: AGC subnet association must reference the AGC resource",
        )

    frontend = resources.get("azurerm_application_load_balancer_frontend.main")
    if frontend is None:
        errors.append("terraform: AGC frontend resource is required")
    else:
        _require_line(
            errors,
            frontend,
            "application_load_balancer_id",
            r"azurerm_application_load_balancer\.main\.id",
            "terraform: AGC frontend must reference the AGC resource",
        )

    waf = resources.get("azurerm_web_application_firewall_policy.main")
    if waf is None:
        errors.append("terraform: AGC WAF policy azurerm_web_application_firewall_policy.main is required")
    else:
        settings = _child_blocks(waf, "policy_settings")
        if not any(
            _has_line(block, "enabled", r"true")
            and _has_line(block, "mode", r'"Prevention"')
            for block in settings
        ):
            errors.append(
                'terraform: AGC WAF policy settings must set enabled = true and mode = "Prevention"'
            )
        if settings:
            policy_settings = settings[0]
            for name, value_pattern, label in (
                ("request_body_check", r"true", "request body check"),
                ("request_body_enforcement", r"true", "request body enforcement"),
                ("file_upload_enforcement", r"true", "file upload enforcement"),
            ):
                if not _has_line(policy_settings, name, value_pattern):
                    errors.append(
                        f"terraform: AGC WAF policy must enable {label} ({name} = true)"
                    )
            for name, label in (
                ("max_request_body_size_in_kb", "max request body size"),
                ("request_body_inspect_limit_in_kb", "request body inspect limit"),
            ):
                match = re.search(
                    rf"(?m)^\s*{name}\s*=\s*(\d+)\s*$", policy_settings
                )
                if match is None or int(match.group(1)) < 8:
                    errors.append(
                        f"terraform: AGC WAF policy must set {name} to at least 8 KB ({label})"
                    )
            upload_match = re.search(
                r"(?m)^\s*file_upload_limit_in_mb\s*=\s*(\d+)\s*$", policy_settings
            )
            if upload_match is None or int(upload_match.group(1)) < 33:
                errors.append(
                    "terraform: AGC WAF file upload limit must be at least 33 MB to cover the 32 MiB upload plus multipart overhead"
                )

        rule_sets = []
        for managed_rules in _child_blocks(waf, "managed_rules"):
            rule_sets.extend(_child_blocks(managed_rules, "managed_rule_set"))
        valid_default = any(
            _has_line(rule_set, "type", r'"Microsoft_DefaultRuleSet"')
            and _has_line(rule_set, "version", r'"2\.1"')
            for rule_set in rule_sets
        )
        unsupported = [
            rule_set
            for rule_set in rule_sets
            if not (
                _has_line(rule_set, "type", r'"Microsoft_DefaultRuleSet"')
                and _has_line(rule_set, "version", r'"2\.1"')
            )
        ]
        if not valid_default or unsupported:
            errors.append(
                "terraform: AGC WAF managed rule set must be Microsoft_DefaultRuleSet 2.1 only (AGC does not support OWASP CRS or DRS 2.2)"
            )

        custom_rules = _child_blocks(waf, 'dynamic "custom_rules"')

        def _allowlist_rule_ok(block: str) -> bool:
            if not (
                _has_line(
                    block,
                    "for_each",
                    r"length\(var\.waf_allowed_ip_cidrs\)\s*>\s*0\s*\?\s*\[1\]\s*:\s*\[\]",
                )
                and _has_line(block, "action", r'"Block"')
            ):
                return False
            conditions = _child_blocks(block, "match_conditions")
            has_ip_condition = any(
                _has_line(condition, "variable_name", r'"RemoteAddr"')
                and _has_line(condition, "operator", r'"IPMatch"')
                and _has_line(condition, "negation_condition", r"true")
                and _has_line(
                    condition, "match_values", r"var\.waf_allowed_ip_cidrs"
                )
                for condition in conditions
            )
            has_challenge_exemption = any(
                _has_line(condition, "variable_name", r'"RequestUri"')
                and _has_line(condition, "operator", r'"BeginsWith"')
                and _has_line(condition, "negation_condition", r"true")
                and _has_line(
                    condition,
                    "match_values",
                    r'\[\s*"/\.well-known/acme-challenge/"\s*\]',
                )
                for condition in conditions
            )
            return has_ip_condition and has_challenge_exemption

        if not any(_allowlist_rule_ok(block) for block in custom_rules):
            errors.append(
                "terraform: AGC WAF must include a RemoteAddr IPMatch allowlist rule "
                "gated with for_each = length(var.waf_allowed_ip_cidrs) > 0 ? [1] : [] "
                "that blocks clients outside var.waf_allowed_ip_cidrs on all paths except "
                'RequestUri beginning with "/.well-known/acme-challenge/"'
            )

    security_policy = resources.get("azurerm_application_load_balancer_security_policy.main")
    if security_policy is None:
        errors.append(
            "terraform: AGC security policy binding to the AGC and WAF policy is required"
        )
    else:
        _require_line(
            errors,
            security_policy,
            "application_load_balancer_id",
            r"azurerm_application_load_balancer\.main\.id",
            "terraform: AGC security policy binding to the AGC and WAF policy is required",
        )
        _require_line(
            errors,
            security_policy,
            "web_application_firewall_policy_id",
            r"azurerm_web_application_firewall_policy\.main\.id",
            "terraform: AGC security policy binding to the AGC and WAF policy is required",
        )
        _require_line(
            errors,
            security_policy,
            "location",
            r"azurerm_resource_group\.main\.location",
            "terraform: AGC security policy binding to the AGC and WAF policy is required",
        )



def _check_edge_diagnostics(
    resources: Dict[str, str],
    variables: Dict[str, str],
    outputs: Dict[str, str],
    errors: List[str],
) -> None:
    enable = variables.get("enable_edge_diagnostics")
    if enable is None:
        errors.append("terraform: variable enable_edge_diagnostics is required")
    else:
        if not _has_line(enable, "type", r"bool"):
            errors.append("terraform: enable_edge_diagnostics must be a bool")
        if not _has_line(enable, "default", r"false"):
            errors.append(
                "terraform: enable_edge_diagnostics must default to false so edge diagnostics stay opt-in"
            )

    retention = variables.get("edge_diagnostics_retention_days")
    if retention is None:
        errors.append("terraform: variable edge_diagnostics_retention_days is required")
    else:
        default_days = _default_number(retention)
        if default_days is None or not 30 <= default_days <= 730:
            errors.append(
                "terraform: edge_diagnostics_retention_days default must be between 30 and 730 days"
            )
        if not any(
            "var.edge_diagnostics_retention_days >= 30" in validation
            and "var.edge_diagnostics_retention_days <= 730" in validation
            for validation in _child_blocks(retention, "validation")
        ):
            errors.append(
                "terraform: edge_diagnostics_retention_days validation must require 30 to 730 days"
            )

    quota = variables.get("edge_diagnostics_daily_quota_gb")
    if quota is None:
        errors.append(
            "terraform: variable edge_diagnostics_daily_quota_gb is required"
        )
    else:
        quota_default = _default_number(quota)
        if quota_default is None or quota_default <= 0:
            errors.append(
                "terraform: edge_diagnostics_daily_quota_gb default must be a positive daily cap"
            )
        if not any(
            "var.edge_diagnostics_daily_quota_gb == -1" in validation
            and "var.edge_diagnostics_daily_quota_gb >= 0.5" in validation
            for validation in _child_blocks(quota, "validation")
        ):
            errors.append(
                "terraform: edge_diagnostics_daily_quota_gb validation must allow -1 or at least 0.5 GB"
            )

    workspace = resources.get("azurerm_log_analytics_workspace.edge")
    if workspace is None:
        errors.append(
            "terraform: optional edge Log Analytics workspace azurerm_log_analytics_workspace.edge is required"
        )
    else:
        _require_line(
            errors,
            workspace,
            "count",
            r"var\.enable_edge_diagnostics\s*\?\s*1\s*:\s*0",
            "terraform: Log Analytics workspace count must be gated by var.enable_edge_diagnostics",
        )
        _require_line(
            errors,
            workspace,
            "name",
            r'"log-\$\{local\.base\}"',
            "terraform: Log Analytics workspace must be named log-${local.base}",
        )
        _require_line(
            errors,
            workspace,
            "sku",
            r'"PerGB2018"',
            'terraform: Log Analytics workspace sku must be "PerGB2018"',
        )
        _require_line(
            errors,
            workspace,
            "retention_in_days",
            r"var\.edge_diagnostics_retention_days",
            "terraform: Log Analytics workspace must use retention_in_days = var.edge_diagnostics_retention_days",
        )
        _require_line(
            errors,
            workspace,
            "daily_quota_gb",
            r"var\.edge_diagnostics_daily_quota_gb",
            "terraform: Log Analytics workspace must use daily_quota_gb = var.edge_diagnostics_daily_quota_gb",
        )
        _require_line(
            errors,
            workspace,
            "tags",
            r"local\.tags",
            "terraform: Log Analytics workspace must use tags = local.tags",
        )

    diagnostic = resources.get("azurerm_monitor_diagnostic_setting.edge")
    if diagnostic is None:
        errors.append(
            "terraform: optional edge diagnostic setting azurerm_monitor_diagnostic_setting.edge is required"
        )
    else:
        _require_line(
            errors,
            diagnostic,
            "count",
            r"var\.enable_edge_diagnostics\s*\?\s*1\s*:\s*0",
            "terraform: edge diagnostic setting count must be gated by var.enable_edge_diagnostics",
        )
        _require_line(
            errors,
            diagnostic,
            "target_resource_id",
            r"azurerm_application_load_balancer\.main\.id",
            "terraform: edge diagnostic setting must target the AGC traffic controller; WAF logs are TrafficControllerFirewallLog on the AGC, not the WAF policy resource",
        )
        _require_line(
            errors,
            diagnostic,
            "log_analytics_workspace_id",
            r"azurerm_log_analytics_workspace\.edge\[0\]\.id",
            "terraform: edge diagnostic setting must send logs to azurerm_log_analytics_workspace.edge[0].id",
        )
        _require_line(
            errors,
            diagnostic,
            "log_analytics_destination_type",
            r'"Dedicated"',
            'terraform: edge diagnostic setting must use log_analytics_destination_type = "Dedicated"',
        )
        categories = set()
        for enabled_log in _child_blocks(diagnostic, "enabled_log"):
            for line in enabled_log.splitlines():
                match = re.match(r'\s*category\s*=\s*"([^"]+)"', line)
                if match:
                    categories.add(match.group(1))
        for category in EDGE_DIAGNOSTIC_CATEGORIES:
            if category not in categories:
                errors.append(
                    f"terraform: edge diagnostic setting must enable {category}"
                )

    for key, block in resources.items():
        if not key.startswith("azurerm_monitor_diagnostic_setting."):
            continue
        target_match = re.search(
            r"(?m)^\s*target_resource_id\s*=\s*(.+)$", block
        )
        if target_match and (
            "azurerm_web_application_firewall_policy" in target_match.group(1)
            or "waf_policy_id" in target_match.group(1)
        ):
            errors.append(
                "terraform: diagnostic settings must not target WAF policy; enable TrafficControllerFirewallLog on the AGC target instead"
            )

    for output, attribute in (
        ("edge_diagnostics_workspace_id", "id"),
        ("edge_diagnostics_workspace_name", "name"),
    ):
        block = outputs.get(output)
        if block is None:
            errors.append(f"terraform: output {output} is required")
        elif not re.search(
            rf'value\s*=\s*var\.enable_edge_diagnostics\s*\?\s*azurerm_log_analytics_workspace\.edge\[0\]\.{attribute}\s*:\s*""',
            block,
        ):
            errors.append(
                f"terraform: output {output} must expose azurerm_log_analytics_workspace.edge[0].{attribute} only when var.enable_edge_diagnostics is true"
            )


def _check_alb_identity(resources: Dict[str, str], errors: List[str]) -> None:
    identity = resources.get("azurerm_user_assigned_identity.alb")
    if identity is None:
        errors.append("terraform: ALB controller user-assigned identity is required")

    credential = resources.get("azurerm_federated_identity_credential.alb")
    if credential is None:
        errors.append("terraform: ALB controller federated credential is required")
    else:
        _require_line(
            errors,
            credential,
            "subject",
            r'"system:serviceaccount:azure-alb-system:alb-controller-sa"',
            "terraform: ALB controller federated credential must use the azure-alb-system alb-controller-sa service account subject",
        )
        _require_line(
            errors,
            credential,
            "issuer",
            r"azurerm_kubernetes_cluster\.main\.oidc_issuer_url",
            "terraform: ALB controller federated credential must trust the AKS OIDC issuer",
        )
        _require_line(
            errors,
            credential,
            "parent_id",
            r"azurerm_user_assigned_identity\.alb\.id",
            "terraform: ALB controller federated credential must reference the ALB identity",
        )

    alb_principal = r"azurerm_user_assigned_identity\.alb\.principal_id"
    node_reader = resources.get("azurerm_role_assignment.alb_node_reader")
    if (
        node_reader is None
        or not _has_line(node_reader, "role_definition_name", r'"Reader"')
        or not _has_line(
            node_reader,
            "scope",
            r"azurerm_kubernetes_cluster\.main\.node_resource_group_id",
        )
        or not _has_line(node_reader, "principal_id", alb_principal)
    ):
        errors.append(
            "terraform: ALB node Reader role assignment on the AKS node resource group is required"
        )

    config_manager = resources.get("azurerm_role_assignment.alb_config_manager")
    if (
        config_manager is None
        or not _has_line(
            config_manager,
            "role_definition_name",
            r'"AppGw for Containers Configuration Manager"',
        )
        or not _has_line(config_manager, "scope", r"azurerm_resource_group\.main\.id")
        or not _has_line(config_manager, "principal_id", alb_principal)
    ):
        errors.append(
            "terraform: ALB configuration manager role assignment on the resource group is required"
        )

    subnet_network = resources.get("azurerm_role_assignment.alb_subnet_network")
    if (
        subnet_network is None
        or not _has_line(
            subnet_network, "role_definition_name", r'"Network Contributor"'
        )
        or not _has_line(subnet_network, "scope", r"azurerm_subnet\.agc\.id")
        or not _has_line(subnet_network, "principal_id", alb_principal)
    ):
        errors.append(
            "terraform: ALB subnet Network Contributor role assignment is required"
        )


def _check_storage(resources: Dict[str, str], errors: List[str]) -> None:
    storage = resources.get("azurerm_storage_account.main")
    if storage is None:
        errors.append("terraform: storage account resource is required")
    else:
        if not _has_line(storage, "public_network_access_enabled", r"false"):
            errors.append(
                "terraform: storage public network access must be disabled (public_network_access_enabled = false)"
            )
        if not _has_line(storage, "shared_access_key_enabled", r"false"):
            errors.append(
                "terraform: storage shared-key access must be disabled (shared_access_key_enabled = false)"
            )
        if not _has_line(storage, "allow_nested_items_to_be_public", r"false"):
            errors.append(
                "terraform: storage anonymous blob access must be disabled (allow_nested_items_to_be_public = false)"
            )
        blob_props = _child_blocks(storage, "blob_properties")
        if not blob_props or not any(
            _has_line(block, "versioning_enabled", r"true") for block in blob_props
        ):
            errors.append(
                "terraform: storage blob_properties must enable versioning_enabled = true"
            )
        if not any(
            _child_blocks(block, "delete_retention_policy") for block in blob_props
        ):
            errors.append(
                "terraform: storage blob_properties must configure delete_retention_policy"
            )
        if not any(
            _child_blocks(block, "container_delete_retention_policy")
            for block in blob_props
        ):
            errors.append(
                "terraform: storage blob_properties must configure container_delete_retention_policy"
            )

    old_container = resources.get("azurerm_storage_container.documents")
    if old_container is not None:
        errors.append(
            "terraform: storage documents container must not use azurerm_storage_container; it uses the data plane and fails with public network access disabled"
        )
    container = resources.get("azapi_resource.documents_container")
    if container is None:
        errors.append(
            "terraform: azapi_resource.documents_container is required to create the private documents container through ARM"
        )
    else:
        if not _has_line(
            container,
            "type",
            r'"Microsoft\.Storage/storageAccounts/blobServices/containers@[0-9-]+"',
        ):
            errors.append(
                "terraform: storage documents container must use type Microsoft.Storage/storageAccounts/blobServices/containers@<version>"
            )
        if not _has_line(container, "name", r'"documents"'):
            errors.append(
                'terraform: storage documents container must be named "documents"'
            )
        if not re.search(
            r'parent_id\s*=\s*"\$\{azurerm_storage_account\.main\.id\}/blobServices/default"',
            container,
        ):
            errors.append(
                "terraform: storage documents container parent_id must be the storage account blobServices/default path"
            )
        if not _has_line(container, "publicAccess", r'"None"'):
            errors.append(
                'terraform: storage documents container must set publicAccess = "None"'
            )

    blob_zone = resources.get("azurerm_private_dns_zone.blob")
    if blob_zone is None or not _has_line(
        blob_zone, "name", r'"privatelink\.blob\.core\.windows\.net"'
    ):
        errors.append(
            "terraform: Blob private DNS zone name must be privatelink.blob.core.windows.net"
        )

    blob_link = resources.get("azurerm_private_dns_zone_virtual_network_link.blob")
    if (
        blob_link is None
        or not _has_line(
            blob_link,
            "private_dns_zone_name",
            r"azurerm_private_dns_zone\.blob\.name",
        )
        or not _has_line(
            blob_link, "virtual_network_id", r"azurerm_virtual_network\.main\.id"
        )
    ):
        errors.append(
            "terraform: Blob private DNS link must connect the Blob zone to the VNet"
        )

    endpoint = resources.get("azurerm_private_endpoint.blob")
    if endpoint is None:
        errors.append("terraform: Blob private endpoint resource is required")
        return
    if not _has_line(endpoint, "subnet_id", r"azurerm_subnet\.private_endpoints\.id"):
        errors.append(
            "terraform: Blob private endpoint subnet must be azurerm_subnet.private_endpoints.id"
        )
    connections = _child_blocks(endpoint, "private_service_connection")
    connection_ok = any(
        _has_line(
            connection,
            "private_connection_resource_id",
            r"azurerm_storage_account\.main\.id",
        )
        and _has_line(connection, "subresource_names", r'\["blob"\]')
        for connection in connections
    )
    if not connection_ok:
        errors.append(
            "terraform: Blob private endpoint private_service_connection must target the storage account blob subresource"
        )
    zone_groups = _child_blocks(endpoint, "private_dns_zone_group")
    group_ok = any(
        _has_line(
            group,
            "private_dns_zone_ids",
            r"\[azurerm_private_dns_zone\.blob\.id\]",
        )
        for group in zone_groups
    )
    if not group_ok:
        errors.append(
            "terraform: Blob private endpoint private_dns_zone_group must reference the Blob private DNS zone"
        )


def _check_postgres(
    main_text: str,
    resources: Dict[str, str],
    variables: Dict[str, str],
    errors: List[str],
) -> None:
    sku = variables.get("postgres_sku_name")
    if sku is None:
        errors.append("terraform: variable postgres_sku_name is required")
    else:
        default = _default_string(sku)
        if default is None or not default.startswith("GP_"):
            errors.append(
                "terraform: postgres_sku_name default must be a General Purpose (GP_) SKU; Burstable does not support zone-redundant HA"
            )
        validations = _child_blocks(sku, "validation")
        reject_burstable = any(
            "var.postgres_sku_name" in validation
            and 'startswith(var.postgres_sku_name, "GP_")' in validation
            and 'startswith(var.postgres_sku_name, "MO_")' in validation
            for validation in validations
        )
        if not reject_burstable:
            errors.append(
                "terraform: postgres_sku_name validation must require a General Purpose (GP_) or Memory Optimized (MO_) SKU"
            )

    primary_zone = variables.get("postgres_primary_zone")
    standby_zone = variables.get("postgres_standby_zone")
    primary_default = _default_string(primary_zone) if primary_zone is not None else None
    standby_default = _default_string(standby_zone) if standby_zone is not None else None
    if primary_zone is None or primary_default not in ("1", "2", "3"):
        errors.append(
            'terraform: postgres_primary_zone variable must default to "1", "2" or "3"'
        )
    if standby_zone is None or standby_default not in ("1", "2", "3"):
        errors.append(
            'terraform: postgres_standby_zone variable must default to "1", "2" or "3"'
        )
    if (
        primary_default in ("1", "2", "3")
        and standby_default in ("1", "2", "3")
        and primary_default == standby_default
    ):
        errors.append(
            "terraform: postgres_standby_zone default must differ from postgres_primary_zone"
        )
    for name, block in (
        ("postgres_primary_zone", primary_zone),
        ("postgres_standby_zone", standby_zone),
    ):
        if block is not None and not any(
            '["1", "2", "3"]' in validation for validation in _child_blocks(block, "validation")
        ):
            errors.append(
                f"terraform: {name} validation must allow only zones 1, 2 or 3"
            )

    retention = variables.get("postgres_backup_retention_days")
    if retention is None:
        errors.append("terraform: variable postgres_backup_retention_days is required")
    else:
        default_days = _default_number(retention)
        if default_days is None or not 7 <= default_days <= 35:
            errors.append(
                "terraform: postgres_backup_retention_days default must be between 7 and 35 days"
            )
        valid_retention = any(
            "var.postgres_backup_retention_days >= 7" in validation
            and "var.postgres_backup_retention_days <= 35" in validation
            for validation in _child_blocks(retention, "validation")
        )
        if not valid_retention:
            errors.append(
                "terraform: postgres_backup_retention_days validation must require 7 to 35 days"
            )

    waf_allowlist = variables.get("waf_allowed_ip_cidrs")
    if waf_allowlist is None:
        errors.append("terraform: variable waf_allowed_ip_cidrs is required")
    elif not any(
        "cidrhost(cidr, 0)" in validation
        for validation in _child_blocks(waf_allowlist, "validation")
    ):
        errors.append(
            "terraform: waf_allowed_ip_cidrs validation must check valid CIDR blocks"
        )

    postgres_zone = resources.get("azurerm_private_dns_zone.postgres")
    if postgres_zone is None:
        errors.append("terraform: PostgreSQL private DNS zone is required")
    else:
        match = re.search(r'(?m)^\s*name\s*=\s*"([^"]+)"\s*$', postgres_zone)
        zone_name = match.group(1) if match else ""
        if not zone_name.endswith(".private.postgres.database.azure.com"):
            errors.append(
                "terraform: PostgreSQL private DNS zone name must end with .private.postgres.database.azure.com and be distinct from the server name"
            )

    postgres_link = resources.get("azurerm_private_dns_zone_virtual_network_link.postgres")
    if (
        postgres_link is None
        or not _has_line(
            postgres_link,
            "private_dns_zone_name",
            r"azurerm_private_dns_zone\.postgres\.name",
        )
        or not _has_line(
            postgres_link, "virtual_network_id", r"azurerm_virtual_network\.main\.id"
        )
    ):
        errors.append(
            "terraform: PostgreSQL private DNS zone link must connect the PostgreSQL zone to the VNet"
        )

    if re.search(
        r'(?m)^\s*resource\s+"azurerm_postgresql_flexible_server_firewall_rule"',
        main_text,
    ):
        errors.append(
            "terraform: PostgreSQL firewall rule resource is forbidden; PostgreSQL must use private access only"
        )

    server = resources.get("azurerm_postgresql_flexible_server.main")
    if server is None:
        errors.append("terraform: PostgreSQL flexible server resource is required")
        return
    if not _has_line(server, "public_network_access_enabled", r"false"):
        errors.append("terraform: PostgreSQL public network access must be disabled")
    if not _has_line(server, "delegated_subnet_id", r"azurerm_subnet\.postgres\.id"):
        errors.append(
            "terraform: PostgreSQL delegated subnet must be azurerm_subnet.postgres.id"
        )
    if not _has_line(
        server, "private_dns_zone_id", r"azurerm_private_dns_zone\.postgres\.id"
    ):
        errors.append(
            "terraform: PostgreSQL private DNS zone must be linked to the server"
        )
    if not _has_line(server, "sku_name", r"var\.postgres_sku_name"):
        errors.append("terraform: PostgreSQL server must use var.postgres_sku_name")
    if not _has_line(server, "zone", r"var\.postgres_primary_zone"):
        errors.append(
            "terraform: PostgreSQL server must use zone = var.postgres_primary_zone"
        )
    if not _has_line(
        server, "backup_retention_days", r"var\.postgres_backup_retention_days"
    ):
        errors.append(
            "terraform: PostgreSQL server must use backup_retention_days = var.postgres_backup_retention_days"
        )
    if not _has_line(server, "auto_grow_enabled", r"true"):
        errors.append("terraform: PostgreSQL storage auto-grow must be enabled")

    high_availability = _child_blocks(server, "high_availability")
    if not any(
        _has_line(block, "mode", r'"ZoneRedundant"')
        and _has_line(block, "standby_availability_zone", r"var\.postgres_standby_zone")
        for block in high_availability
    ):
        errors.append(
            'terraform: PostgreSQL high availability must use mode = "ZoneRedundant" with standby_availability_zone = var.postgres_standby_zone'
        )

    preconditions = []
    for lifecycle in _child_blocks(server, "lifecycle"):
        preconditions.extend(_child_blocks(lifecycle, "precondition"))
    if not any(
        "var.postgres_primary_zone != var.postgres_standby_zone" in block
        for block in preconditions
    ):
        errors.append(
            "terraform: PostgreSQL lifecycle precondition must require different primary and standby zones"
        )
    if not _has_line(
        server,
        "depends_on",
        r"\[azurerm_private_dns_zone_virtual_network_link\.postgres\]",
    ):
        errors.append(
            "terraform: PostgreSQL server must set depends_on = [azurerm_private_dns_zone_virtual_network_link.postgres]"
        )

    keda_owner = resources.get("azurerm_role_assignment.keda_owner")
    if (
        keda_owner is None
        or not _has_line(
            keda_owner,
            "role_definition_name",
            r'"Azure Service Bus Data Owner"',
        )
        or not _has_line(
            keda_owner,
            "scope",
            r"azurerm_servicebus_queue\.documents\.id",
        )
        or not _has_line(
            keda_owner,
            "principal_id",
            r"azurerm_user_assigned_identity\.keda\.principal_id",
        )
    ):
        errors.append(
            'terraform: KEDA must have Azure Service Bus Data Owner role on azurerm_servicebus_queue.documents'
        )

    secure_transport = resources.get(
        "azurerm_postgresql_flexible_server_configuration.require_secure_transport"
    )
    if (
        secure_transport is None
        or not _has_line(secure_transport, "name", r'"require_secure_transport"')
        or not _has_line(secure_transport, "value", r'"ON"')
    ):
        errors.append(
            "terraform: require_secure_transport configuration must be ON"
        )
    pgbouncer = resources.get(
        "azurerm_postgresql_flexible_server_configuration.pgbouncer"
    )
    if (
        pgbouncer is None
        or not _has_line(pgbouncer, "name", r'"pgbouncer\.enabled"')
        or not _has_line(pgbouncer, "value", r'"true"')
    ):
        errors.append(
            'terraform: pgbouncer.enabled configuration must be "true"'
        )


def check_versions_text(text: str) -> List[str]:
    errors: List[str] = []
    text = _strip_hcl(text)
    if not re.search(
        r'azurerm\s*=\s*\{[^}]*version\s*=\s*">= 4\.39\.0, < 5\.0\.0"',
        text,
        re.S,
    ):
        errors.append(
            f'terraform: azurerm provider constraint must be "{AZURERM_CONSTRAINT}" for AGC resources'
        )
    if not re.search(
        r'azapi\s*=\s*\{[^}]*version\s*=\s*">= 2\.0\.0, < 3\.0\.0"',
        text,
        re.S,
    ):
        errors.append(
            f'terraform: azapi provider constraint must be "{AZAPI_CONSTRAINT}" to create the private Blob container through ARM'
        )
    return errors


def check_terraform_text(
    main_text: str, variables_text: str, outputs_text: str
) -> List[str]:
    errors: List[str] = []
    main_text = _strip_hcl(main_text)
    variables_text = _strip_hcl(variables_text)
    outputs_text = _strip_hcl(outputs_text)
    resources = _resource_blocks(main_text)
    variables = _variable_blocks(variables_text)
    outputs = _blocks(outputs_text, OUTPUT_RE)

    _check_network(main_text, resources, errors)
    _check_agc(resources, errors)
    _check_edge_diagnostics(resources, variables, outputs, errors)
    _check_alb_identity(resources, errors)
    _check_storage(resources, errors)
    _check_postgres(main_text, resources, variables, errors)

    for name, expected in REQUIRED_OUTPUTS.items():
        block = outputs.get(name)
        if block is None:
            errors.append(f"terraform: output {name} is required")
        elif not re.search(
            rf"(?m)^\s*value\s*=\s*{re.escape(expected)}\s*$", block
        ):
            errors.append(f"terraform: output {name} must expose {expected}")

    return errors


def check_workflow_text(text: str) -> List[str]:
    errors: List[str] = []

    for name in ("API_HOSTNAME", "ACME_EMAIL"):
        if not re.search(
            rf"(?m)^      {name}:\s*\$\{{\{{\s*vars\.{name}\s*\}}\}}\s*$", text
        ):
            errors.append(f"workflow: {name} must come from vars.{name}")

    for env_line, variable in (
        (
            "      TF_VAR_enable_edge_diagnostics: ${{ vars.ENABLE_EDGE_DIAGNOSTICS || 'false' }}",
            "ENABLE_EDGE_DIAGNOSTICS",
        ),
        (
            "      TF_VAR_edge_diagnostics_retention_days: ${{ vars.EDGE_DIAGNOSTICS_RETENTION_DAYS || '30' }}",
            "EDGE_DIAGNOSTICS_RETENTION_DAYS",
        ),
        (
            "      TF_VAR_edge_diagnostics_daily_quota_gb: ${{ vars.EDGE_DIAGNOSTICS_DAILY_QUOTA_GB || '1' }}",
            "EDGE_DIAGNOSTICS_DAILY_QUOTA_GB",
        ),
    ):
        if env_line not in text:
            errors.append(
                f"workflow: {env_line.strip().split(':', 1)[0]} must come from vars.{variable} with its opt-in default"
            )

    preflight = _find_step(text, "Check required configuration")
    if preflight is None:
        errors.append("workflow: Check required configuration preflight step is required")
    else:
        code = _step_code(preflight)
        required: Optional[List[str]] = None
        for line in code.splitlines():
            if line.startswith("for name in ") and line.endswith("; do"):
                required = line[len("for name in ") : -len("; do")].split()
                break
        if required is None:
            errors.append("workflow: preflight required-variable loop is required")
        else:
            for name in ("API_HOSTNAME", "ACME_EMAIL"):
                if name not in required:
                    errors.append(f"workflow: preflight must require {name}")
        hostname_guard = (
            'if [[ ! "$API_HOSTNAME" =~ '
            "^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]{2,63}$ ]]; then"
        )
        if hostname_guard not in code:
            errors.append(
                "workflow: preflight must validate API_HOSTNAME as a lowercase DNS hostname with no scheme, port or path"
            )
        email_guard = (
            'if [[ ! "$ACME_EMAIL" =~ '
            "^[^@[:space:]]+@[^@[:space:]]+\\.[^@[:space:]]+$ ]]; then"
        )
        if email_guard not in code:
            errors.append(
                "workflow: preflight must validate ACME_EMAIL as an email address"
            )

    read_outputs = _find_step(text, "Read Terraform outputs")
    if read_outputs is None:
        errors.append("workflow: Read Terraform outputs step is required")
    else:
        code = _step_code(read_outputs)
        for variable, output in (
            ("ALB_CLIENT_ID", "alb_controller_identity_client_id"),
            ("AGC_FRONTEND_FQDN", "agc_frontend_fqdn"),
        ):
            expected = f'echo "{variable}=$(terraform output -raw {output})"'
            if expected not in code:
                errors.append(
                    f"workflow: Read Terraform outputs must export {variable} from {output}"
                )

    alb = _find_step(text, "Install AGC ALB Controller")
    alb_code = ""
    if alb is None:
        errors.append("workflow: Install AGC ALB Controller step is required")
    else:
        alb_code = _step_code(alb)
        for fragment, message in (
            (
                "oci://mcr.microsoft.com/application-lb/charts/alb-controller",
                "workflow: ALB Controller must install the Microsoft ALB Controller OCI chart",
            ),
            (
                "--namespace azure-alb-system",
                "workflow: ALB Controller must install in azure-alb-system",
            ),
            (
                "--version 1.13.1",
                "workflow: ALB Controller must pin chart version 1.13.1",
            ),
            (
                "--set albController.podIdentity.clientID=\"$ALB_CLIENT_ID\"",
                "workflow: ALB Controller must set albController.podIdentity.clientID from ALB_CLIENT_ID",
            ),
            (
                "--set albController.installGatewayApiCRDs=true",
                "workflow: ALB Controller must set albController.installGatewayApiCRDs=true",
            ),
            (
                "--set albController.securityPolicyFeatureFlag=true",
                "workflow: ALB Controller must enable the WAF security policy feature",
            ),
            (
                "kubectl -n azure-alb-system rollout status deployment/alb-controller",
                "workflow: ALB Controller must wait for its rollout",
            ),
            (
                "kubectl get gatewayclass azure-alb-external",
                "workflow: ALB Controller must verify the azure-alb-external GatewayClass",
            ),
        ):
            if fragment not in alb_code:
                errors.append(message)

    cert_manager = _find_step(text, "Install cert-manager")
    cert_code = ""
    if cert_manager is None:
        errors.append("workflow: Install cert-manager step is required")
    else:
        cert_code = _step_code(cert_manager)
        for fragment, message in (
            (
                "oci://quay.io/jetstack/charts/cert-manager",
                "workflow: cert-manager must install the Jetstack OCI chart",
            ),
            (
                "--namespace cert-manager",
                "workflow: cert-manager must install in the cert-manager namespace",
            ),
            (
                "--version v1.19.3",
                "workflow: cert-manager must pin chart version v1.19.3",
            ),
            (
                "--set config.enableGatewayAPI=true",
                "workflow: cert-manager must enable Gateway API support",
            ),
            (
                "--set crds.enabled=true",
                "workflow: cert-manager must install its CRDs",
            ),
            (
                "kubectl -n cert-manager rollout status deployment/cert-manager",
                "workflow: cert-manager must wait for the cert-manager rollout",
            ),
            (
                "kubectl -n cert-manager rollout status deployment/cert-manager-cainjector",
                "workflow: cert-manager must wait for the cainjector rollout",
            ),
            (
                "kubectl -n cert-manager rollout status deployment/cert-manager-webhook",
                "workflow: cert-manager must wait for the webhook rollout",
            ),
        ):
            if fragment not in cert_code:
                errors.append(message)

    connect = _find_step(text, "Connect to AKS")
    app_install = re.search(
        r'helm upgrade --install[^\n]*\$RELEASE_NAME[^\n]*infra/helm/stratum', text
    )
    if connect is not None and alb is not None and alb.start() < connect.start():
        errors.append("workflow: ALB Controller must install after Connect to AKS")
    if alb is not None and cert_manager is not None:
        if cert_manager.start() < alb.start():
            errors.append(
                "workflow: cert-manager must install after the ALB Controller so Gateway API CRDs exist"
            )
    if app_install is not None and alb is not None and alb.start() > app_install.start():
        errors.append("workflow: ALB Controller must install before the app chart")
    if (
        app_install is not None
        and cert_manager is not None
        and cert_manager.start() > app_install.start()
    ):
        errors.append("workflow: cert-manager must install before the app chart")

    verify = _find_step(text, "Verify ingress")
    if verify is None:
        errors.append("workflow: Verify ingress step is required")
    else:
        code = _step_code(verify)
        for resource in (
            "gateway",
            "httproute",
            "certificate",
            "issuer",
            "webapplicationfirewallpolicy.alb.networking.azure.io",
        ):
            fragment = (
                f'kubectl -n "$NAMESPACE" get {resource} --request-timeout=30s'
            )
            if fragment not in code:
                errors.append(
                    f"workflow: Verify ingress must list {resource} with a bounded request timeout"
                )
        for condition, label in (
            ("Programmed=True", "Gateway"),
            ("Ready=True", "Certificate"),
            ("Accepted=True", "WebApplicationFirewallPolicy"),
        ):
            if f"--for=condition={condition}" not in code:
                errors.append(
                    f"workflow: Verify ingress must wait for {label} condition {condition}"
                )
        for line in re.findall(r"kubectl[^\n]*\bwait\b[^\n]*(?:\\\n[^\n]*)*", code):
            if "--request-timeout" in line:
                errors.append(
                    "workflow: Verify ingress kubectl wait must not pass --request-timeout (caps watch stream)"
                )

    return errors


def check_docs_text(runbook_text: str, deploy_text: str) -> List[str]:
    errors: List[str] = []
    for fragment in (
        "terraform state rm azurerm_storage_container.documents",
        "terraform import -var-file=deploy.local.tfvars azapi_resource.documents_container",
    ):
        if fragment not in runbook_text:
            errors.append(
                "docs: runbook must document the documents container state migration with "
                f"`{fragment}`"
            )
    start = runbook_text.find("### 4.1 Existing deployments")
    end = runbook_text.find("\n## ", start) if start != -1 else -1
    cutover = runbook_text[start:end if end != -1 else None] if start != -1 else ""
    if not cutover:
        errors.append(
            "docs: runbook must include the section 4.1 existing-deployment cutover"
        )
    if "name-availability gate" not in runbook_text:
        errors.append(
            "docs: runbook must reconcile existing deployments with the name-availability gate"
        )
    for fragment, message in (
        (
            "PostgreSQL replacement",
            "docs: runbook must document the PostgreSQL migration prerequisite "
            "(PostgreSQL replacement blocker) for existing deployments",
        ),
        (
            "pg_dump --format=custom",
            "docs: runbook must document the PostgreSQL migration dump step with pg_dump",
        ),
        (
            "pg_restore --no-owner --no-acl",
            "docs: runbook must document the PostgreSQL migration restore step with pg_restore",
        ),
        (
            "autoscaling.keda.sh/paused=true",
            "docs: runbook must pause KEDA before scaling the worker down for the PostgreSQL cutover",
        ),
        (
            "Wait at least 5 minutes",
            "docs: runbook must wait for the Service Bus queue lock window before the PostgreSQL cutover dump",
        ),
        (
            "activeMessageCount",
            "docs: runbook must record the Service Bus queue counters before the PostgreSQL cutover dump",
        ),
        (
            "az lock create",
            "docs: runbook must restore the resource group lock if the cutover stops before the approved apply",
        ),
        (
            "azurerm_role_assignment.aks_acr_pull",
            "docs: runbook must retire the old AKS AcrPull role assignment while the resource group lock is absent",
        ),
    ):
        if fragment not in cutover:
            errors.append(message)
    for label, text in (("runbook", runbook_text), ("deploy guide", deploy_text)):
        if (
            "https://$API_HOSTNAME/readyz" in text
            or "http://$API_HOSTNAME/readyz" in text
        ):
            errors.append(
                f"docs: {label} public edge checks must use /healthz, not /readyz; /readyz is internal"
            )
        if "https://$API_HOSTNAME/healthz" not in text:
            errors.append(
                f"docs: {label} public edge checks must use https://$API_HOSTNAME/healthz"
            )
        for fragment in (
            "enable_edge_diagnostics",
            "TrafficControllerAccessLog",
            "TrafficControllerFirewallLog",
            "alertmanager.webhook.url",
        ):
            if fragment not in text:
                errors.append(
                    f"docs: {label} must document {fragment} for public edge diagnostics and alerts"
                )
    if "ALERT_WEBHOOK_URL" not in deploy_text:
        errors.append(
            "docs: deploy guide must document ALERT_WEBHOOK_URL for the optional Alertmanager webhook receiver"
        )
    return errors


def check_repo(repo: Path = REPO) -> List[str]:
    errors: List[str] = []
    paths = {
        "main": repo / MAIN,
        "variables": repo / VARIABLES,
        "outputs": repo / OUTPUTS,
        "versions": repo / VERSIONS,
        "workflow": repo / WORKFLOW,
        "runbook": repo / RUNBOOK,
        "deploy_doc": repo / DEPLOY_DOC,
    }
    missing = False
    for label, path in paths.items():
        if not path.is_file():
            errors.append(f"missing {path}")
            missing = True
    if missing:
        return errors
    errors.extend(
        check_versions_text(paths["versions"].read_text())
    )
    errors.extend(
        check_terraform_text(
            paths["main"].read_text(),
            paths["variables"].read_text(),
            paths["outputs"].read_text(),
        )
    )
    errors.extend(check_workflow_text(paths["workflow"].read_text()))
    errors.extend(
        check_docs_text(
            paths["runbook"].read_text(), paths["deploy_doc"].read_text()
        )
    )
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
    print("Private access and ingress checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
