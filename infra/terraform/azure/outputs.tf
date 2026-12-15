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
