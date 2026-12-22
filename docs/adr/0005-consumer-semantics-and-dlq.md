# ADR-005: One consumer contract, two DLQ mechanisms

**Status:** Accepted

## Context

Service Bus has a native dead-letter queue and a delivery count. Kafka has
neither. If the port exposes only `ack` and `nack`, the two adapters behave
differently under poison messages.

## Decision

The consumer port has three outcomes (`ack`, `retry`, `dead_letter`) and a
separate settlement for a live lease (`reschedule`):

- `ack` — delete or commit the message.
- `retry(nextAttempt, delay)` — schedule an ordinary transient failure again.
  Kafka publishes to `<topic>.retry` with `x-attempt` and `x-not-before`
  headers. Service Bus abandons the message and uses its delivery count.
- `reschedule(delay)` — delay a document whose lease another worker holds.
  Kafka uses the retry topic and keeps the same attempt count. Service Bus
  schedules a fresh copy and completes the current message. The copy starts at
  delivery count 1, so a live lease cannot dead-letter a document that is still
  indexing.
- `dead_letter(code)` — park the message. Kafka publishes to `<topic>.dlq` with
  `x-error-code`. Service Bus calls `dead_letter_message(reason=code)`.

The worker loop dead-letters an ordinary failure when `attempt >= MAX_ATTEMPTS`
(default 3). The document is marked `FAILED` with the same code first. A
`document_busy` outcome uses `reschedule` and never reaches this check.

## Compression

Kafka records use gzip on both sides. The Go publisher sets
`kgo.GzipCompression`. aiokafka reads gzip with the Python standard library;
Snappy needs a native package that the worker image does not carry. The
worker's retry and DLQ producer also sets `compression_type="gzip"`.

Snappy was the earlier default. The first live run crash-looped the consumer
with `UnsupportedCodecError` until both sides used gzip. Change both sides
together, and run `scripts/smoke.sh` after the change.

## Replay and retention

`stratum-dlq` supports both broker backends.

On Kafka it reads the DLQ topic without committing an operator group offset.
`list` reads one page and prints a per-partition cursor (`PARTITION:OFFSET,...`)
when more events remain; `--after` resumes. A partial or timed-out page always
prints the cursor, so it cannot look complete. `replay --all` follows the
cursor until the topic end. `replay --document` scans pages until it finds that
document, then replays the matching events on that page; the atomic requeue
deduplicates them. A read that times out before the end is reported as
incomplete and exits nonzero, never as an empty topic.

On Service Bus (`BROKER_BACKEND=servicebus`, `SERVICEBUS_FQDN`,
`SERVICEBUS_QUEUE`) it uses the native dead-letter sub-queue with
`DefaultAzureCredential`. `list` peeks without locking or removing messages and
uses a sequence-number cursor; because a peek can return fewer messages than
requested, it probes the next sequence number before it reports that no more
messages remain. `replay --all` receives with peek-lock, runs each message
through the same atomic requeue, and completes only messages that were
replayed. Skipped, invalid and failed messages stay in the dead-letter queue
and are abandoned after the scan so a later run sees them immediately;
redelivered duplicate sequence numbers are ignored and abandoned. The scan
finishes with a peek for messages it did not see, so a dead letter locked by
another receiver marks the run incomplete and exits nonzero. `replay --document`
replays matching messages and leaves non-matching messages untouched.
Non-dry-run replay starts at the head and rejects `--after`.

A dry run on either backend does not query the database; it counts parseable
events that would be attempted, and on Service Bus it only peeks.

Replay locks a `FAILED` document row, returns it to `PENDING`, and inserts a new
outbox row with the original payload in one transaction. The existing relay
publishes that row; the worker sees attempt 1 because the row has no attempt
header. A crash cannot leave the document `PENDING` without an event. A
document that is `PENDING`, `INDEXED`, in flight or missing is skipped, so a
second `--all` run adds no outbox row and reports why each event was skipped.

Kafka keeps the DLQ topic for 30 days (topic `retention.ms`). Service Bus sets a
30-day default message TTL, so dead letters expire there too. The admin command
covers both backends; native Service Bus access needs the Data Receiver role
and the database URL.

## Consequences

- Poison documents cannot loop. The error code is stable and queryable.
- Kafka has two extra topics and a worker-side delay (capped at 30 s). A delay
  queue would remove the wait but adds a scheduler; deferred.
- Service Bus has no delayed abandon in this design, so ordinary retries are
  immediate. Busy retries use a scheduled copy, get a delay, and start with a
  fresh delivery count.
- The worker identity needs both Data Receiver and Data Sender on the Service
  Bus queue. The sender role is used only for busy reschedules. The operator
  identity for `stratum-dlq` needs Data Receiver.
- Service Bus dead letters are removed only after a successful requeue;
  skipped, invalid and failed messages remain for evidence.
- `x-attempt` starts at 1 on first delivery.
