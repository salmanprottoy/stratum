terraform {
  required_version = ">= 1.9.0"

  # The resource group, storage account, container and key are supplied by
  # `terraform init -backend-config=...` in the deploy workflow. Entra ID
  # auth keeps the state account free of static storage keys.
  backend "azurerm" {
    use_azuread_auth = true
  }

  required_providers {
    azapi = {
      source  = "azure/azapi"
      version = ">= 2.0.0, < 3.0.0"
    }
    azurerm = {
      source  = "hashicorp/azurerm"
      version = ">= 4.39.0, < 5.0.0"
    }
  }
}

provider "azurerm" {
  features {}
  subscription_id = var.subscription_id
}
