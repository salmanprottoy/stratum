output "resource_group" {
  value = azurerm_resource_group.main.name
}

output "cluster_name" {
  value = azurerm_kubernetes_cluster.main.name
}

output "acr_name" {
  value = azurerm_container_registry.main.name
}

output "acr_login_server" {
  value = azurerm_container_registry.main.login_server
}

output "tenant_id" {
  value = data.azurerm_client_config.current.tenant_id
}

output "namespace" {
  value = var.namespace
}

output "release_name" {
  value = var.release_name
}

output "postgres_admin_login" {
  value = var.postgres_admin_login
}

output "servicebus_namespace" {
  value = azurerm_servicebus_namespace.main.name
}

output "storage_account" {
  value = azurerm_storage_account.main.name
}

output "postgres_fqdn" {
  value = azurerm_postgresql_flexible_server.main.fqdn
}

output "api_identity_client_id" {
  value = azurerm_user_assigned_identity.api.client_id
}

output "worker_identity_client_id" {
  value = azurerm_user_assigned_identity.worker.client_id
}

output "keda_identity_client_id" {
  value = azurerm_user_assigned_identity.keda.client_id
}

output "oidc_issuer_url" {
  value = azurerm_kubernetes_cluster.main.oidc_issuer_url
}

output "budget_name" {
  value = azurerm_consumption_budget_subscription.main.name
}

output "resource_group_lock" {
  value = azurerm_management_lock.resource_group.name
}

output "vnet_name" {
  value = azurerm_virtual_network.main.name
}

output "vnet_address_space" {
  value = azurerm_virtual_network.main.address_space
}

output "agc_id" {
  value = azurerm_application_load_balancer.main.id
}

output "agc_frontend_name" {
  value = azurerm_application_load_balancer_frontend.main.name
}

output "agc_frontend_fqdn" {
  value = azurerm_application_load_balancer_frontend.main.fully_qualified_domain_name
}

output "agc_subnet_prefix" {
  value = local.agc_subnet_prefix
}

output "waf_policy_id" {
  value = azurerm_web_application_firewall_policy.main.id
}

output "alb_controller_identity_client_id" {
  value = azurerm_user_assigned_identity.alb.client_id
}

output "postgres_private_dns_zone" {
  value = azurerm_private_dns_zone.postgres.name
}

output "edge_diagnostics_workspace_id" {
  value = var.enable_edge_diagnostics ? azurerm_log_analytics_workspace.edge[0].id : ""
}

output "edge_diagnostics_workspace_name" {
  value = var.enable_edge_diagnostics ? azurerm_log_analytics_workspace.edge[0].name : ""
}
