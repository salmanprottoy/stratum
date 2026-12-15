# 34: AKS deployment

**What to run:** The parked AKS, Service Bus and Terraform deployment in
[`docs/deploy/aks-servicebus-runbook.md`](../../../docs/deploy/aks-servicebus-runbook.md).
This ticket holds the AKS evidence. Ticket 25 is the kind/KEDA run.

**Blocked by:** 27

**Start after ticket 27 closes. This run supplies the live Service Bus
evidence that closes ticket 28.**

**Status:** ready-for-human

**Verification:** Not run. The runbook is a draft and matches the chart fixes
in `8999f1d` and KEDA chart 2.21.1. No AKS cluster, Service Bus namespace or
Terraform state exists. An operator with Azure access must run the runbook on
an approved test subscription.

- [ ] The release owner approves the runbook, subscription, values and cost.
- [ ] Follow runbook sections 5 to 10; preflight and plan (sections 3 and 4)
      close ticket 27 before this step.
- [ ] Record the evidence from runbook section 10.4, including the code
      commit, KEDA chart version, image digests, queue roles, dead-letter
      count, and worker scale-out and scale-in.
- [ ] Update ticket 27 with the Terraform plan and apply result.
- [ ] Update ticket 28 with the live Service Bus result.
