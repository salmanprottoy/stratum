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
