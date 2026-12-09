# ADR-001: Pluggable broker port

**Status:** Accepted

## Context

Local development must cost nothing and run without cloud credentials. Azure
deployments need Service Bus with workload identity. Coupling handlers to one
SDK makes both harder.

## Decision

Define publisher and consumer contracts in the application layer.

- Go: `broker.Publisher` with a `franz-go` Kafka adapter and an `azservicebus`
  adapter.
- Python: `KafkaBroker` and `ServiceBusBroker` behind one `Delivery` shape.
- Selection: `BROKER_BACKEND=kafka|servicebus`.

## Consequences

- Local runs use Redpanda; Azure runs use Service Bus. The wire envelope is the
  same.
- Two adapters must pass the same behavioural tests. The consumer semantics ADR
  (0005) covers the differences.
- About 150 lines of adapter glue are the cost of avoiding vendor lock-in.
