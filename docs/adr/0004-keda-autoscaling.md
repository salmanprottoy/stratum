# ADR-004: KEDA on queue depth, not CPU

**Status:** Accepted

## Context

The worker waits on the LLM, embeddings and blob storage. CPU stays low during a
burst, so a CPU HPA does not scale out.

## Decision

Scale `ai-worker` with a KEDA `ScaledObject`:

- Kafka/Redpanda: consumer-group lag, `lagThreshold: "5"`.
- Service Bus: `messageCount > 5` using `TriggerAuthentication` with
  `provider: azure-workload`.
- Cloud: `minReplicaCount: 0`, max 10. kind: minimum 1, max 5.

## Consequences

- Scale-to-zero saves idle cost. Cold start is one image pull plus Python
  startup.
- Scale-in must not kill an in-flight extraction. The worker sets
  `terminationGracePeriodSeconds: 60` and processes one message at a time.
- Pod churn can cause Kafka rebalances. A cooperative-sticky assignor is the
  next improvement.
