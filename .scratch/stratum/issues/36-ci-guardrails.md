# 36: CI guardrails for chart and Terraform drift

**What to build:** CI checks that would have caught the PR #16 drift: render checks for the AKS values, a policy check for forbidden Terraform secret resources, and one pinned Terraform version for CI and Terraform version managers.

**Blocked by:** 24

**Status:** ready-for-human

**Verification:** The guardrail unit tests failed first with `ModuleNotFoundError: No module named 'check_aks_render'`. After adding the scripts, 19 guardrail tests pass with `python3 -m unittest discover -s scripts/ci -p 'test_*.py'`. `helm template` with `values-aks.yaml` passes `scripts/ci/check_aks_render.py`; the script fails on Ingress, a missing seed Job, a migrate `DATABASE_URL` from `secretKeyRef`, a non-numeric or wrong UID, worker replicas above zero, `minReplicaCount` above zero, a Service Bus connection string, a non-empty provider key, a non-empty seed key, a missing workload identity label and missing values placeholders. `scripts/ci/check_terraform_policy.py infra/terraform/azure` passes and rejects authorization-rule, storage-account-key and `_sas` resource or data types. `.terraform-version` pins 1.15.8 for version managers that read it, and the CI terraform job reads the same file for `setup-terraform` before running the policy check, `fmt`, `init -backend=false` and `validate`. The helm job runs the guardrail tests and AKS render check. `make check` passes with the new `test-guardrails` target. All acceptance checks pass; this ticket awaits the pull request merge, after which its status becomes `done`.

- [x] The AKS render check rejects the PR #16 drift and passes on the current `values-aks.yaml`.
- [x] The Terraform policy check rejects authorization-rule, storage-account-key and SAS resources and passes on `infra/terraform/azure`.
- [x] `.terraform-version` pins Terraform 1.15.8, and CI reads the same file.
- [x] `make check` is green.
