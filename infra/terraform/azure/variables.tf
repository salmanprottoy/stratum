variable "subscription_id" {
  description = "Azure subscription to deploy into."
  type        = string
}

variable "name_prefix" {
  description = "Short lowercase prefix for every resource."
  type        = string
  default     = "stratum"
}

variable "environment" {
  description = "Environment suffix, for example dev or staging."
  type        = string
  default     = "dev"
}

variable "location" {
  description = "Azure region."
  type        = string
  default     = "westeurope"
}

variable "namespace" {
  description = "Kubernetes namespace that runs the chart."
  type        = string
  default     = "stratum"
}

variable "release_name" {
  description = "Helm release name. Federated credential subjects depend on it."
  type        = string
  default     = "stratum"
}

variable "postgres_admin_login" {
  description = "PostgreSQL flexible server administrator login."
  type        = string
  default     = "stratumadmin"
}

variable "postgres_admin_password" {
  description = "PostgreSQL administrator password. Supply through a secret store."
  type        = string
  sensitive   = true
}

variable "postgres_sku_name" {
  description = "PostgreSQL flexible server SKU. Use General Purpose or Memory Optimized; Burstable does not support zone-redundant high availability."
  type        = string
  default     = "GP_Standard_D2ds_v5"

  validation {
    condition     = startswith(var.postgres_sku_name, "GP_") || startswith(var.postgres_sku_name, "MO_")
    error_message = "postgres_sku_name must be a General Purpose (GP_) or Memory Optimized (MO_) SKU; Burstable does not support zone-redundant high availability."
  }
}

variable "postgres_primary_zone" {
  description = "Availability zone for the PostgreSQL primary server."
  type        = string
  default     = "1"

  validation {
    condition     = contains(["1", "2", "3"], var.postgres_primary_zone)
    error_message = "postgres_primary_zone must be one of 1, 2 or 3."
  }
}

variable "postgres_standby_zone" {
  description = "Availability zone for the PostgreSQL zone-redundant standby server. Must differ from postgres_primary_zone."
  type        = string
  default     = "2"

  validation {
    condition     = contains(["1", "2", "3"], var.postgres_standby_zone)
    error_message = "postgres_standby_zone must be one of 1, 2 or 3."
  }
}

variable "postgres_backup_retention_days" {
  description = "PostgreSQL backup retention in days."
  type        = number
  default     = 14

  validation {
    condition     = var.postgres_backup_retention_days >= 7 && var.postgres_backup_retention_days <= 35
    error_message = "postgres_backup_retention_days must be between 7 and 35."
  }
}

variable "waf_allowed_ip_cidrs" {
  description = "Optional client IP CIDR allowlist for the public API. Empty allows all client IPs through the WAF managed rules."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.waf_allowed_ip_cidrs : can(cidrhost(cidr, 0))])
    error_message = "waf_allowed_ip_cidrs must contain valid IP CIDR blocks."
  }
}

variable "enable_edge_diagnostics" {
  description = "Enable optional AGC access logs and WAF firewall logs in Log Analytics. Off by default for cost control."
  type        = bool
  default     = false
}

variable "edge_diagnostics_retention_days" {
  description = "Log Analytics retention in days for optional AGC/WAF edge diagnostics."
  type        = number
  default     = 30

  validation {
    condition     = var.edge_diagnostics_retention_days >= 30 && var.edge_diagnostics_retention_days <= 730
    error_message = "edge_diagnostics_retention_days must be between 30 and 730."
  }
}

variable "edge_diagnostics_daily_quota_gb" {
  description = "Daily Log Analytics ingestion quota in GB for optional AGC/WAF edge diagnostics, or -1 for no quota. Default 1 GB caps unexpected log cost."
  type        = number
  default     = 1

  validation {
    condition     = var.edge_diagnostics_daily_quota_gb == -1 || var.edge_diagnostics_daily_quota_gb >= 0.5
    error_message = "edge_diagnostics_daily_quota_gb must be -1 or at least 0.5."
  }
}

variable "deploy_principal_id" {
  description = "Object ID of the Microsoft Entra service principal that runs the GitHub deploy workflow. When set, Terraform grants AcrPush on the registry and Azure Kubernetes Service RBAC Cluster Admin on the cluster. Leave empty to skip those assignments."
  type        = string
  default     = ""
}

variable "monthly_budget_amount" {
  description = "Monthly Azure subscription budget amount in the subscription billing currency, at least 1. The deployment creates alerts at 80% actual, 100% forecasted and 100% actual."
  type        = number
  default     = 100

  validation {
    condition     = var.monthly_budget_amount >= 1
    error_message = "monthly_budget_amount must be at least 1."
  }
}

variable "budget_alert_email" {
  description = "Email address that receives Azure budget alerts. Required so a budget alert has a real recipient."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.budget_alert_email))
    error_message = "budget_alert_email must be a valid email address."
  }
}

variable "tags" {
  description = "Tags applied to every resource."
  type        = map(string)
  default = {
    project = "stratum"
    owner   = "platform"
  }
}
