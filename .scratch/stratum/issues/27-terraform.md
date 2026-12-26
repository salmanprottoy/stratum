# 27: Azure Terraform

**What to build:** AKS with OIDC and workload identity, federated credentials, Service Bus with max delivery three, Blob, Postgres and ACR.

**Blocked by:** 23

**Status:** done-unverified

**Verification:** `terraform fmt -check -recursive`, `terraform init -backend=false` and `terraform validate` pass locally with Terraform 1.15.8 (darwin_arm64), azurerm 4.81.0 and azapi 2.14.0. Validation reports `Success! The configuration is valid.` Revalidated on 2026-12-21 after ticket 41 added the VNet/subnets, AGC/WAF, ALB identity, private endpoints/DNS, zone-redundant PostgreSQL and the ARM-managed private Blob container (`azapi_resource.documents_container`) with provider constraints azurerm `>= 4.39.0, < 5.0.0` and azapi `>= 2.0.0, < 3.0.0`; no plan was produced. CI uses Terraform 1.15.8. No plan was produced (no Azure credentials), so "no static secret in the plan" is unchecked. The plan steps and checks are in runbook section 4. The operator needs Terraform 1.9.0 or later. Applying the ticket 41 VNet-based module to an existing pre-ticket-41 cluster would replace AKS; reselect the VNet before any plan. The plan check covers the resources Terraform creates: no Service Bus authorization rule, storage account key or SAS resource. The Service Bus namespace keeps SAS local auth at the provider default (`local_auth_enabled = true`); no key or connection string is passed to the pods.

- [ ] `terraform fmt -check`, `init -backend=false` and `validate` pass; no static secret appears in the plan. — With Terraform 1.15.8, fmt, init -backend=false and validate pass locally. No plan was produced (no Azure credentials). Record the plan resource types, the check for authorization-rule and `_sas` resources, the sensitive `administrator_password` line and the apply result.
- [x] `make check` is green.
