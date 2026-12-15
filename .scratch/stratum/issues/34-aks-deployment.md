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
- [ ] Update ticket 27 with the Terraform plan and apply result.
- [ ] Update ticket 28 with the live Service Bus result.
