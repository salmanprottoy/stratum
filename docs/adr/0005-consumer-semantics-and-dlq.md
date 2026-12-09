# ADR-005: One consumer contract, two DLQ mechanisms

**Status:** Accepted

## Context

Service Bus has a native dead-letter queue and a delivery count. Kafka has
neither. If the port exposes only `ack` and `nack`, the two adapters behave
differently under poison messages.

## Decision

The consumer port has three outcomes:

- `ack` — delete or commit the message.
- `retry(nextAttempt, delay)` — schedule the same event again. Kafka publishes
  to `<topic>.retry` with `x-attempt` and `x-not-before` headers. Service Bus
  abandons the message and uses its delivery count.
- `dead_letter(code)` — park the message. Kafka publishes to `<topic>.dlq` with
  `x-error-code`. Service Bus calls `dead_letter_message(reason=code)`.

The worker loop dead-letters when `attempt >= MAX_ATTEMPTS` (default 3). The
document is marked `FAILED` with the same code first.

## Compression

Kafka records use gzip on both sides. The Go publisher sets
`kgo.GzipCompression`. aiokafka reads gzip with the Python standard library;
Snappy needs a native package that the worker image does not carry. The
worker's retry and DLQ producer also sets `compression_type="gzip"`.

Snappy was the earlier default. The first live run crash-looped the consumer
with `UnsupportedCodecError` until both sides used gzip. Change both sides
together, and run `scripts/smoke.sh` after the change.

## Consequences

- Poison documents cannot loop. The error code is stable and queryable.
- Kafka has two extra topics and a worker-side delay (capped at 30 s). A delay
  queue would remove the wait but adds a scheduler; deferred.
- Service Bus has no delayed abandon in this design, so retries are immediate.
- `x-attempt` starts at 1 on first delivery.
