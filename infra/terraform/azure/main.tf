locals {
  base = lower(replace("${var.name_prefix}${var.environment}", "/[^a-z0-9]/", ""))
  # Storage accounts are limited to 24 characters and must be globally unique.
  storage_name = substr(local.base, 0, 24)
  # ACR names allow alphanumerics only, up to 50 characters.
  acr_name = substr(local.base, 0, 50)
  tags     = merge(var.tags, { environment = var.environment })
}

data "azurerm_client_config" "current" {}

resource "azurerm_resource_group" "main" {
  name     = "rg-${local.base}"
  location = var.location
  tags     = local.tags
}

# ---------------------------------------------------------------------------
# Cost and delete guardrails (ticket 34)
# ---------------------------------------------------------------------------

resource "azurerm_consumption_budget_subscription" "main" {
  name            = "budget-${local.base}-monthly"
  subscription_id = "/subscriptions/${var.subscription_id}"
  amount          = var.monthly_budget_amount
  time_grain      = "Monthly"

  time_period {
    # Azure requires the first day of a month for a monthly budget. Ignore later
    # drift so a new month does not replace the budget on every plan.
    start_date = formatdate("YYYY-MM-01'T'00:00:00Z", timestamp())
  }

  notification {
    enabled        = true
    threshold      = 80
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_emails = [var.budget_alert_email]
  }

  notification {
    enabled        = true
    threshold      = 100
    operator       = "GreaterThan"
    threshold_type = "Forecasted"
    contact_emails = [var.budget_alert_email]
  }

  notification {
    enabled        = true
    threshold      = 100
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_emails = [var.budget_alert_email]
  }

  lifecycle {
    ignore_changes = [time_period]
  }
}

resource "azurerm_management_lock" "resource_group" {
  name       = "lock-${local.base}-rg"
  scope      = azurerm_resource_group.main.id
  lock_level = "CanNotDelete"
  notes      = "Stratum deployment guardrail (ticket 34): remove only through a reviewed teardown."

  lifecycle {
    prevent_destroy = true
  }
}

# ---------------------------------------------------------------------------
# AKS with OIDC issuer and workload identity (ADR-003)
# ---------------------------------------------------------------------------

resource "azurerm_kubernetes_cluster" "main" {
  name                = "aks-${local.base}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  dns_prefix          = "stratum"
  sku_tier            = "Free"

  oidc_issuer_enabled       = true
  workload_identity_enabled = true

  identity {
    type = "SystemAssigned"
  }

  default_node_pool {
    name       = "system"
    node_count = 2
    vm_size    = "Standard_D2s_v5"
  }

  network_profile {
    network_plugin = "azure"
    network_policy = "azure"
  }

  azure_active_directory_role_based_access_control {
    azure_rbac_enabled = true
    tenant_id          = data.azurerm_client_config.current.tenant_id
  }

  tags = local.tags
}

resource "azurerm_container_registry" "main" {
  name                = local.acr_name
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  sku                 = "Basic"
  admin_enabled       = false
  tags                = local.tags
}

resource "azurerm_role_assignment" "aks_acr_pull" {
  scope                = azurerm_container_registry.main.id
  role_definition_name = "AcrPull"
  principal_id         = azurerm_kubernetes_cluster.main.kubelet_identity[0].object_id
}

# The GitHub deploy principal pushes images and deploys the chart. These
# assignments are optional so a local operator can apply without the workflow.
resource "azurerm_role_assignment" "deploy_acr_push" {
  count                = var.deploy_principal_id == "" ? 0 : 1
  scope                = azurerm_container_registry.main.id
  role_definition_name = "AcrPush"
  principal_id         = var.deploy_principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "deploy_aks_cluster_admin" {
  count                = var.deploy_principal_id == "" ? 0 : 1
  scope                = azurerm_kubernetes_cluster.main.id
  role_definition_name = "Azure Kubernetes Service RBAC Cluster Admin"
  principal_id         = var.deploy_principal_id
  principal_type       = "ServicePrincipal"
}

# ---------------------------------------------------------------------------
# Service Bus: native DLQ, max delivery count 3
# ---------------------------------------------------------------------------

resource "azurerm_servicebus_namespace" "main" {
  name                = "sb-${local.base}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "Standard"
  tags                = local.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_servicebus_queue" "documents" {
  name         = "documents"
  namespace_id = azurerm_servicebus_namespace.main.id

  max_delivery_count                   = 3
  dead_lettering_on_message_expiration = true
  # A long indexing run must not lose its receive lock. Five minutes is the
  # Service Bus maximum; the worker lease remains ten minutes.
  lock_duration = "PT5M"
  # Messages, including dead letters, expire after 30 days.
  default_message_ttl = "P30D"

  lifecycle {
    prevent_destroy = true
  }
}

# ---------------------------------------------------------------------------
# Blob storage
# ---------------------------------------------------------------------------

resource "azurerm_storage_account" "main" {
  name                            = local.storage_name
  resource_group_name             = azurerm_resource_group.main.name
  location                        = azurerm_resource_group.main.location
  account_tier                    = "Standard"
  account_replication_type        = "LRS"
  min_tls_version                 = "TLS1_2"
  allow_nested_items_to_be_public = false
  public_network_access_enabled   = true
  tags                            = local.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_storage_container" "documents" {
  name                  = "documents"
  storage_account_id    = azurerm_storage_account.main.id
  container_access_type = "private"

  lifecycle {
    prevent_destroy = true
  }
}

# ---------------------------------------------------------------------------
# PostgreSQL 17 with pgvector
# Production should use private access and a delegated subnet instead of the
# Azure-services firewall rule below.
# ---------------------------------------------------------------------------

resource "azurerm_postgresql_flexible_server" "main" {
  name                   = "pg-${local.base}"
  resource_group_name    = azurerm_resource_group.main.name
  location               = azurerm_resource_group.main.location
  version                = "17"
  administrator_login    = var.postgres_admin_login
  administrator_password = var.postgres_admin_password
  storage_mb             = 32768
  sku_name               = "B_Standard_B1ms"
  zone                   = "1"

  public_network_access_enabled = true
  tags                          = local.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_postgresql_flexible_server_database" "stratum" {
  name      = "stratum"
  server_id = azurerm_postgresql_flexible_server.main.id
  charset   = "UTF8"
  collation = "en_US.utf8"

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_postgresql_flexible_server_configuration" "pgvector" {
  name      = "azure.extensions"
  server_id = azurerm_postgresql_flexible_server.main.id
  value     = "VECTOR"
}

resource "azurerm_postgresql_flexible_server_firewall_rule" "azure_services" {
  name             = "allow-azure-services"
  server_id        = azurerm_postgresql_flexible_server.main.id
  start_ip_address = "0.0.0.0"
  end_ip_address   = "0.0.0.0"
}

# ---------------------------------------------------------------------------
# Workload identities and federated credentials
# ---------------------------------------------------------------------------

resource "azurerm_user_assigned_identity" "api" {
  name                = "id-${local.base}-api"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags
}

resource "azurerm_user_assigned_identity" "worker" {
  name                = "id-${local.base}-worker"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags
}

resource "azurerm_user_assigned_identity" "keda" {
  name                = "id-${local.base}-keda"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags
}

resource "azurerm_federated_identity_credential" "api" {
  name                = "fc-api"
  resource_group_name = azurerm_resource_group.main.name
  parent_id           = azurerm_user_assigned_identity.api.id
  audience            = ["api://AzureADTokenExchange"]
  issuer              = azurerm_kubernetes_cluster.main.oidc_issuer_url
  subject             = "system:serviceaccount:${var.namespace}:${var.release_name}-stratum-api"
}

resource "azurerm_federated_identity_credential" "worker" {
  name                = "fc-worker"
  resource_group_name = azurerm_resource_group.main.name
  parent_id           = azurerm_user_assigned_identity.worker.id
  audience            = ["api://AzureADTokenExchange"]
  issuer              = azurerm_kubernetes_cluster.main.oidc_issuer_url
  subject             = "system:serviceaccount:${var.namespace}:${var.release_name}-stratum-worker"
}

resource "azurerm_federated_identity_credential" "keda" {
  name                = "fc-keda"
  resource_group_name = azurerm_resource_group.main.name
  parent_id           = azurerm_user_assigned_identity.keda.id
  audience            = ["api://AzureADTokenExchange"]
  issuer              = azurerm_kubernetes_cluster.main.oidc_issuer_url
  subject             = "system:serviceaccount:kube-system:keda-operator"
}

resource "azurerm_role_assignment" "api_blob" {
  scope                = azurerm_storage_container.documents.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

resource "azurerm_role_assignment" "api_send" {
  scope                = azurerm_servicebus_queue.documents.id
  role_definition_name = "Azure Service Bus Data Sender"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

resource "azurerm_role_assignment" "worker_blob" {
  scope                = azurerm_storage_container.documents.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.worker.principal_id
}

resource "azurerm_role_assignment" "worker_receive" {
  scope                = azurerm_servicebus_queue.documents.id
  role_definition_name = "Azure Service Bus Data Receiver"
  principal_id         = azurerm_user_assigned_identity.worker.principal_id
}

resource "azurerm_role_assignment" "worker_send" {
  scope                = azurerm_servicebus_queue.documents.id
  role_definition_name = "Azure Service Bus Data Sender"
  principal_id         = azurerm_user_assigned_identity.worker.principal_id
}

resource "azurerm_role_assignment" "keda_receive" {
  scope                = azurerm_servicebus_queue.documents.id
  role_definition_name = "Azure Service Bus Data Receiver"
  principal_id         = azurerm_user_assigned_identity.keda.principal_id
}
