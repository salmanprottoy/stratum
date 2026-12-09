# 27: Azure Terraform

**What to build:** AKS with OIDC and workload identity, federated credentials, Service Bus with max delivery three, Blob, Postgres and ACR.

**Blocked by:** 23

**Status:** ready-for-agent

- [ ] `terraform fmt -check`, `init -backend=false` and `validate` pass; no static secret appears in the plan.
- [ ] The acceptance test failed first, then passed; `make check` is green.
