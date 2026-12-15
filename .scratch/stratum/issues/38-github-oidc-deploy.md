# 38: GitHub OIDC deploy workflow

**What to build:** A manual GitHub Actions workflow that uses OIDC to build and push both images to ACR, plan and apply Terraform against remote state, install KEDA, and deploy the chart to AKS. Add the one-time bootstrap for state and OIDC, guardrail tests and docs.

**Blocked by:** 27

**Status:** done-unverified

**Verification:** The workflow, render and bootstrap guardrail tests were written first and failed with `ModuleNotFoundError: No module named 'check_deploy_workflow'` and `ModuleNotFoundError: No module named 'render_aks_values'`. The implementation adds a manual `workflow_dispatch` workflow with a `main` guard, the `aks` environment, `id-token: write`, no static Azure credential, SHA-pinned actions, a saved Terraform plan that is applied only from the saved file, remote state through the `azurerm` backend with Entra ID auth, commit-SHA image tags (a rerun can overwrite the tag; record the digest), KEDA 2.21.1 and an atomic Helm release. It installs `kubelogin` v0.2.22 into `$HOME/.local/bin`, adds that directory to `$GITHUB_PATH` and converts the kubeconfig to `azurecli` authentication for non-interactive `kubectl`. The one-time bootstrap creates or reuses an explicitly identified Entra app, creates private state storage with shared-key and blob public access disabled, sets any existing state container to private, creates the federated credential for `repo:<owner>/<repo>:environment:aks` and grants the deploy principal roles. The guardrail and render suites pass (145 tests), `check_deploy_workflow.py` passes, Terraform 1.15.8 `fmt`, `init -backend=false` and `validate` pass, and `helm lint` plus `helm template` pass with a generated overlay. Review findings were fixed after new tests failed first for password whitespace, explicit app selection, SHA-pinned actions, the saved-plan apply check, `kubelogin` authentication and private state container access. No Azure credentials were available, so the workflow, bootstrap and live AKS deployment were not run. PR #21 was merged into `main` on 2026-12-15 (`68f0480`); this ticket is `done-unverified` only for the live run, which ticket 34 keeps.

- [x] The workflow is manual only, runs only from `main`, uses the `aks` environment, requests only `contents: read` and `id-token: write`, and has a non-cancelling concurrency group.
- [x] Terraform uses the `azurerm` remote backend with Entra ID auth; the workflow initializes it with backend config, saves a plan and applies that plan.
- [x] The workflow builds both images for `linux/amd64`, pushes them to ACR with the commit SHA tag (reruns can overwrite the tag; record digests), installs KEDA 2.21.1 and deploys the chart with a generated values overlay.
- [x] A bootstrap script and docs cover the state account, Entra app, federated credential, role assignments, GitHub environment and secrets.
- [x] Guardrail and render tests pass, and `make check` is green.
- [ ] Run the workflow against an approved Azure subscription and record the evidence in ticket 34.
