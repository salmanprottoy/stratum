# 34: AKS deployment

**What to run:** The automated GitHub OIDC deployment in
[`docs/deploy/github-oidc-deploy.md`](../../../docs/deploy/github-oidc-deploy.md),
or the manual break-glass path in
[`docs/deploy/aks-servicebus-runbook.md`](../../../docs/deploy/aks-servicebus-runbook.md).
This ticket holds the AKS evidence. Ticket 25 is the kind/KEDA run.

**Blocked by:** 27

**Start after ticket 27 closes. This run supplies the live Service Bus
evidence that closes ticket 28.**

**Status:** ready-for-human

**Verification:** Not run. The deploy workflow and bootstrap were added in
ticket 38, but no Azure subscription, AKS cluster, Service Bus namespace or
Terraform state was available. The runbook matches the chart fixes in
`8999f1d` and KEDA chart 2.21.1. An operator with Azure access must run the
workflow or the manual runbook on an approved test subscription.

**Safety guardrails:** Implemented in code and guardrail tests, not
live-verified. Terraform creates a monthly subscription budget alert (80%
actual, 100% forecasted, 100% actual) to a required `BUDGET_ALERT_EMAIL`, a
`CanNotDelete` lock on the application resource group, and `prevent_destroy`
lifecycles for the lock and the PostgreSQL, Storage and Service Bus data
services. The bootstrap adds a `CanNotDelete` lock to the state resource
group and enables blob versioning and 30-day blob delete retention on the
state account. Before deploying, the workflow reserves job time, records
whether the application release was live and its baseline rollback target (or
`uninstall` for a non-live release), and verifies the target manifest. It runs
the post-deploy smoke test immediately after the chart deploy. On smoke
failure it verifies that the current Helm revision is still the revision it
deployed, refuses automatic upgrade rollback when migrations were applied or
unknown, and otherwise restores the baseline or uninstalls the first or
non-live release. After smoke passes it checks both rollback histories and
manifests. Poll timeouts consume a smoke attempt, and the emergency access
revocation procedure documents the lock step needed while keeping the
deployment running. See
[`docs/deploy/github-oidc-deploy.md`](../../../docs/deploy/github-oidc-deploy.md)
and [`docs/deploy/aks-servicebus-runbook.md`](../../../docs/deploy/aks-servicebus-runbook.md).

Review pass (2026-12-19): fixed fresh CodeRabbit findings on PR #24: recorded
pre-deploy release state, added revision-ownership and migration-compatibility
guards around automatic rollback, moved smoke before post-deploy verification
so a failed rollback-evidence gate cannot leave an unverified app active,
added job-time reservation and step limits, made safety checks parse executable
shell and HCL heredocs, enforced exact bootstrap and curl options, parsed
quoted workflow step keys, handled curl timeout 28 in smoke polls, loaded Helm
history as UTF-8, and updated seed Job and emergency lock-revocation guidance.

- [ ] The release owner approves the workflow, subscription, values and cost.
- [ ] Bootstrap remote state and the OIDC identity, create the `aks`
      environment, and run the deploy workflow from `main`.
- [ ] Follow runbook sections 5 to 10 for the manual break-glass path;
      preflight and plan (sections 3 and 4) close ticket 27 before this step.
- [ ] Record the evidence from runbook section 10.4, including the code
      commit, KEDA chart version, image digests, queue roles, dead-letter
      count, and worker scale-out and scale-in.
- [ ] Verify the observability stack: observability Pods Ready, Prometheus
      targets up, the four SLO rules loaded, Alertmanager receiving alerts,
      Grafana `Stratum pipeline` dashboard, and one Jaeger trace.
- [ ] Confirm the budget alert, application and state resource locks, state
      blob versioning/soft delete, `prevent_destroy` protections, post-deploy
      smoke result and rollback path summary in the live run.
- [ ] Update ticket 27 with the Terraform plan and apply result.
- [ ] Update ticket 28 with the live Service Bus result.
