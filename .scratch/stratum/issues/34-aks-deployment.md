# 34: AKS deployment

**What to run:** The parked AKS, Service Bus and Terraform deployment in
[`docs/deploy/aks-servicebus-runbook.md`](../../../docs/deploy/aks-servicebus-runbook.md).
This ticket holds the AKS evidence. Ticket 25 is the kind/KEDA run.

**Blocked by:** 27, 28

**Start only after tickets 27 and 28 close.**

**Status:** ready-for-human

**Verification:** Not run. The runbook is a draft. No AKS cluster, Service Bus
namespace or Terraform state exists. An operator with Azure access must run
the runbook on an approved test subscription.

- [ ] The release owner approves the runbook, subscription, values and cost.
- [ ] Follow the runbook from preflight to live verification.
- [ ] Record the evidence from runbook section 10.4.
- [ ] Update ticket 27 with the Terraform plan and apply result.
- [ ] Update ticket 28 with the live Service Bus result.
