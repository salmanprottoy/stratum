locals {
  base = lower(replace("${var.name_prefix}${var.environment}", "/[^a-z0-9]/", ""))
  # Storage accounts are limited to 24 characters and must be globally unique.
  storage_name = substr(local.base, 0, 24)
  # ACR names allow alphanumerics only, up to 50 characters.
  acr_name = substr(local.base, 0, 50)
  tags     = merge(var.tags, { environment = var.environment })

  # The VNet is created before AKS and cannot overlap the default AKS service
  # CIDR (10.0.0.0/16). Change these values only before the first apply.
  vnet_address_space             = "10.20.0.0/16"
  aks_subnet_prefix              = "10.20.0.0/20"
  agc_subnet_prefix              = "10.20.16.0/24"
  private_endpoint_subnet_prefix = "10.20.17.0/24"
  postgres_subnet_prefix         = "10.20.18.0/24"
}

data "azurerm_client_config" "current" {}

resource "azurerm_resource_group" "main" {
  name     = "rg-${local.base}"
  location = var.location
  tags     = local.tags
}

# ---------------------------------------------------------------------------
# Network: AKS, Application Gateway for Containers, private endpoints and
# delegated PostgreSQL subnet
# ---------------------------------------------------------------------------

resource "azurerm_virtual_network" "main" {
  name                = "vnet-${local.base}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  address_space       = [local.vnet_address_space]
  tags                = local.tags
}

resource "azurerm_subnet" "aks" {
  name                 = "snet-aks"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [local.aks_subnet_prefix]
}

resource "azurerm_subnet" "agc" {
  name                 = "snet-agc"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [local.agc_subnet_prefix]

  delegation {
    name = "agc"

    service_delegation {
      name    = "Microsoft.ServiceNetworking/trafficControllers"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
}

resource "azurerm_subnet" "private_endpoints" {
  name                 = "snet-private-endpoints"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [local.private_endpoint_subnet_prefix]

  private_endpoint_network_policies = "Disabled"
}

resource "azurerm_subnet" "postgres" {
  name                 = "snet-postgres"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = [local.postgres_subnet_prefix]

  delegation {
    name = "postgres"

    service_delegation {
      name    = "Microsoft.DBforPostgreSQL/flexibleServers"
      actions = ["Microsoft.Network/virtualNetworks/subnets/join/action"]
    }
  }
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
    name           = "system"
    node_count     = 2
    vm_size        = "Standard_D2s_v5"
    vnet_subnet_id = azurerm_subnet.aks.id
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
# Application Gateway for Containers (AGC) with WAF (ticket 41)
# ---------------------------------------------------------------------------

resource "azurerm_web_application_firewall_policy" "main" {
  name                = "waf-${local.base}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags

  policy_settings {
    enabled                          = true
    mode                             = "Prevention"
    request_body_check               = true
    request_body_enforcement         = true
    request_body_inspect_limit_in_kb = 128
    max_request_body_size_in_kb      = 128
    file_upload_enforcement          = true
    file_upload_limit_in_mb          = 40
  }

  managed_rules {
    managed_rule_set {
      # AGC supports DRS 2.1 (and optional Bot Manager 1.1), not OWASP CRS.
      type    = "Microsoft_DefaultRuleSet"
      version = "2.1"
    }
  }

  dynamic "custom_rules" {
    for_each = length(var.waf_allowed_ip_cidrs) > 0 ? [1] : []

    content {
      name      = "AllowConfiguredClientIps"
      priority  = 100
      rule_type = "MatchRule"
      action    = "Block"

      match_conditions {
        match_variables {
          variable_name = "RemoteAddr"
        }

        operator           = "IPMatch"
        negation_condition = true
        match_values       = var.waf_allowed_ip_cidrs
      }

      # Let's Encrypt HTTP-01 validators are not in the client allowlist.
      # Block other non-listed clients but exempt the challenge path.
      match_conditions {
        match_variables {
          variable_name = "RequestUri"
        }

        operator           = "BeginsWith"
        negation_condition = true
        match_values       = ["/.well-known/acme-challenge/"]
      }
    }
  }
}

resource "azurerm_application_load_balancer" "main" {
  name                = "alb-${local.base}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tags                = local.tags
}

resource "azurerm_application_load_balancer_subnet_association" "main" {
  name                         = "agc-subnet-association-${local.base}"
  application_load_balancer_id = azurerm_application_load_balancer.main.id
  subnet_id                    = azurerm_subnet.agc.id
}

resource "azurerm_application_load_balancer_frontend" "main" {
  name                         = "frontend-${local.base}"
  application_load_balancer_id = azurerm_application_load_balancer.main.id
}

resource "azurerm_application_load_balancer_security_policy" "main" {
  name                               = "waf-policy-${local.base}"
  application_load_balancer_id       = azurerm_application_load_balancer.main.id
  location                           = azurerm_resource_group.main.location
  web_application_firewall_policy_id = azurerm_web_application_firewall_policy.main.id
}

# ---------------------------------------------------------------------------
# Optional public edge diagnostics (ticket 44): AGC access and WAF firewall
# logs in a Log Analytics workspace. Off by default to control cost.
# ---------------------------------------------------------------------------

resource "azurerm_log_analytics_workspace" "edge" {
  count = var.enable_edge_diagnostics ? 1 : 0

  name                = "log-${local.base}"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "PerGB2018"
  retention_in_days   = var.edge_diagnostics_retention_days
  daily_quota_gb      = var.edge_diagnostics_daily_quota_gb
  tags                = local.tags
}

# AGC emits access logs and WAF firewall logs as resource logs on the traffic
# controller. Microsoft publishes no supported log categories for the WAF
# policy resource, so do not target azurerm_web_application_firewall_policy.
resource "azurerm_monitor_diagnostic_setting" "edge" {
  count = var.enable_edge_diagnostics ? 1 : 0

  name                           = "diag-edge-${local.base}"
  target_resource_id             = azurerm_application_load_balancer.main.id
  log_analytics_workspace_id     = azurerm_log_analytics_workspace.edge[0].id
  log_analytics_destination_type = "Dedicated"

  enabled_log {
    category = "TrafficControllerAccessLog"
  }

  enabled_log {
    category = "TrafficControllerFirewallLog"
  }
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
  public_network_access_enabled   = false
  shared_access_key_enabled       = false
  tags                            = local.tags

  blob_properties {
    versioning_enabled = true

    delete_retention_policy {
      days = 30
    }

    container_delete_retention_policy {
      days = 30
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

# azurerm_storage_container uses the Blob data plane, which is unreachable
# from the Terraform runner when public network access is disabled. Create the
# private container through ARM instead.
resource "azapi_resource" "documents_container" {
  type      = "Microsoft.Storage/storageAccounts/blobServices/containers@2022-09-01"
  name      = "documents"
  parent_id = "${azurerm_storage_account.main.id}/blobServices/default"

  body = {
    properties = {
      publicAccess = "None"
    }
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "azurerm_private_dns_zone" "blob" {
  name                = "privatelink.blob.core.windows.net"
  resource_group_name = azurerm_resource_group.main.name
}

resource "azurerm_private_dns_zone_virtual_network_link" "blob" {
  name                  = "blob-dns-link-${local.base}"
  resource_group_name   = azurerm_resource_group.main.name
  private_dns_zone_name = azurerm_private_dns_zone.blob.name
  virtual_network_id    = azurerm_virtual_network.main.id
  registration_enabled  = false
}

resource "azurerm_private_endpoint" "blob" {
  name                = "pe-${local.base}-blob"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  subnet_id           = azurerm_subnet.private_endpoints.id

  private_service_connection {
    name                           = "blob-${local.base}"
    is_manual_connection           = false
    private_connection_resource_id = azurerm_storage_account.main.id
    subresource_names              = ["blob"]
  }

  private_dns_zone_group {
    name                 = "blob"
    private_dns_zone_ids = [azurerm_private_dns_zone.blob.id]
  }

  tags = local.tags

  depends_on = [azurerm_private_dns_zone_virtual_network_link.blob]
}

# ---------------------------------------------------------------------------
# PostgreSQL 17 with pgvector: private access, General Purpose,
# zone-redundant HA in distinct availability zones
# ---------------------------------------------------------------------------

resource "azurerm_private_dns_zone" "postgres" {
  name                = "${local.base}.private.postgres.database.azure.com"
  resource_group_name = azurerm_resource_group.main.name
}

resource "azurerm_private_dns_zone_virtual_network_link" "postgres" {
  name                  = "postgres-dns-link-${local.base}"
  resource_group_name   = azurerm_resource_group.main.name
  private_dns_zone_name = azurerm_private_dns_zone.postgres.name
  virtual_network_id    = azurerm_virtual_network.main.id
  registration_enabled  = false
}

resource "azurerm_postgresql_flexible_server" "main" {
  name                          = "pg-${local.base}"
  resource_group_name           = azurerm_resource_group.main.name
  location                      = azurerm_resource_group.main.location
  version                       = "17"
  administrator_login           = var.postgres_admin_login
  administrator_password        = var.postgres_admin_password
  storage_mb                    = 32768
  sku_name                      = var.postgres_sku_name
  zone                          = var.postgres_primary_zone
  backup_retention_days         = var.postgres_backup_retention_days
  auto_grow_enabled             = true
  delegated_subnet_id           = azurerm_subnet.postgres.id
  private_dns_zone_id           = azurerm_private_dns_zone.postgres.id
  public_network_access_enabled = false
  tags                          = local.tags

  high_availability {
    mode                      = "ZoneRedundant"
    standby_availability_zone = var.postgres_standby_zone
  }

  lifecycle {
    prevent_destroy = true

    precondition {
      condition     = var.postgres_primary_zone != var.postgres_standby_zone
      error_message = "postgres_primary_zone and postgres_standby_zone must be different for zone-redundant high availability."
    }
  }

  depends_on = [azurerm_private_dns_zone_virtual_network_link.postgres]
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

resource "azurerm_postgresql_flexible_server_configuration" "require_secure_transport" {
  name      = "require_secure_transport"
  server_id = azurerm_postgresql_flexible_server.main.id
  value     = "ON"
}

resource "azurerm_postgresql_flexible_server_configuration" "pgbouncer" {
  name      = "pgbouncer.enabled"
  server_id = azurerm_postgresql_flexible_server.main.id
  value     = "true"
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

resource "azurerm_user_assigned_identity" "alb" {
  name                = "id-${local.base}-alb"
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

resource "azurerm_federated_identity_credential" "alb" {
  name                = "fc-alb"
  resource_group_name = azurerm_resource_group.main.name
  parent_id           = azurerm_user_assigned_identity.alb.id
  audience            = ["api://AzureADTokenExchange"]
  issuer              = azurerm_kubernetes_cluster.main.oidc_issuer_url
  subject             = "system:serviceaccount:azure-alb-system:alb-controller-sa"
}

resource "azurerm_role_assignment" "api_blob" {
  scope                = azapi_resource.documents_container.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

resource "azurerm_role_assignment" "api_send" {
  scope                = azurerm_servicebus_queue.documents.id
  role_definition_name = "Azure Service Bus Data Sender"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

resource "azurerm_role_assignment" "worker_blob" {
  scope                = azapi_resource.documents_container.id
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

# The KEDA azure-servicebus scaler reads queue runtime/management metrics
# (ActiveMessageCount), which requires Data Owner on the queue scope.
resource "azurerm_role_assignment" "keda_owner" {
  scope                = azurerm_servicebus_queue.documents.id
  role_definition_name = "Azure Service Bus Data Owner"
  principal_id         = azurerm_user_assigned_identity.keda.principal_id
}

resource "azurerm_role_assignment" "alb_node_reader" {
  scope                = azurerm_kubernetes_cluster.main.node_resource_group_id
  role_definition_name = "Reader"
  principal_id         = azurerm_user_assigned_identity.alb.principal_id
}

resource "azurerm_role_assignment" "alb_config_manager" {
  scope                = azurerm_resource_group.main.id
  role_definition_name = "AppGw for Containers Configuration Manager"
  principal_id         = azurerm_user_assigned_identity.alb.principal_id
}

resource "azurerm_role_assignment" "alb_subnet_network" {
  scope                = azurerm_subnet.agc.id
  role_definition_name = "Network Contributor"
  principal_id         = azurerm_user_assigned_identity.alb.principal_id
}
