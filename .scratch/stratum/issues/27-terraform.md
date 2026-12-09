# 27: Azure Terraform

**What to build:** AKS with OIDC and workload identity, federated credentials, Service Bus with max delivery three, Blob, Postgres and ACR.

**Blocked by:** 23

**Status:** done-unverified

**Verification:** `terraform fmt -check` and `terraform validate` pass. No plan was produced (no Azure credentials), so "no static secret in the plan" is unchecked.

- [ ] `terraform fmt -check`, `init -backend=false` and `validate` pass; no static secret appears in the plan. — fmt/validate pass; no plan was produced.
- [x] `make check` is green.
