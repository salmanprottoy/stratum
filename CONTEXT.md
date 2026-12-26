# Stratum domain context

## Glossary

| Term | Meaning |
|---|---|
| **Tenant** | An isolated customer. Every document, chunk and API key belongs to exactly one tenant. |
| **API key** | A bearer secret that resolves to one tenant. Only its SHA-256 digest is stored. |
| **Document** | One uploaded file and its lifecycle state: `PENDING`, `PROCESSING`, `INDEXED`, `FAILED`. |
| **Chunk** | A deterministic, overlapping text slice of a document, with one 1536-dimension half-precision embedding. |
| **Idempotency key** | A client-supplied value, unique per tenant, that makes an upload replayable. |
| **Outbox event** | A versioned event row committed in the same transaction as the document change. |
| **Relay** | The process that publishes unpublished outbox rows with `FOR UPDATE SKIP LOCKED`. |
| **Envelope** | The wire format around every event: IDs, tenant, correlation, trace context, time and payload. |
| **Attempt** | One delivery of one event to the worker, counted from 1. |
| **Dead-letter queue (DLQ)** | Where poison messages go after the attempt limit or a permanent failure. |
| **Replay** | An operator action that returns a `FAILED` document to `PENDING` and queues a new outbox event in one transaction. |
| **Retry** | A tenant API action that returns its `FAILED` document to `PENDING` and queues a new outbox event in one transaction. |
| **Retention** | The age after which published outbox rows and dead-letter messages are deleted. |
| **Claim** | The atomic `PENDING -> PROCESSING` transition that gives one worker a lease on a document. |
| **Lease sweep** | Recovering a document whose `PROCESSING` lease expired by returning it to `PENDING` with a new outbox event. |
| **Extraction** | Text plus structured metadata (`title`, `summary`, `language`, `document_type`, `entities`). |
| **Hybrid search** | Full-text and vector retrieval fused with Reciprocal Rank Fusion. |
| **Rate limit** | A per-tenant fixed-window request budget shared across API replicas. |
| **Upload quota** | A per-tenant cap on document count and stored bytes, checked at upload commit. |
| **AI spend cap** | A per-tenant monthly budget in microdollars for paid embedding and extraction calls. |
| **Spend reservation** | A conservative pre-call charge that is settled to actual token usage or released on failure. |

## Invariants

1. A document change and its outbox event commit together or not at all.
2. Every tenant-scoped query filters on `tenant_id`. Cross-tenant reads return
   `404`.
3. A document has at most one chunk set. Reprocessing deletes then inserts in
   one transaction.
4. Only a `PENDING` document, one whose `PROCESSING` lease expired, or a
   `FAILED` document with error code `ai_spend_cap_exceeded` can be claimed.
5. A permanent failure marks `FAILED` with a stable code and dead-letters the
   message. A transient failure is retried, up to three attempts.
6. Publishing is at-least-once. Consumers must tolerate duplicates.
7. Adds use `halfvec(1536)` with cosine distance. The embedding model dimension
   is part of the contract.
8. No static cloud credential is mounted into a pod in the cloud profile.
9. Request rate limits, upload quotas and AI spend caps are enforced per tenant
   in shared storage across replicas.

## Status machine

```text
PENDING --claim--> PROCESSING --complete--> INDEXED
   |                    |
   |                    +--permanent error--> FAILED
   +--permanent error? only after a claim, so FAILED is always preceded by PROCESSING
```

`FAILED` is terminal for the worker, except for the narrow
`ai_spend_cap_exceeded` reclaim case: after the tenant's AI budget is restored
or a new UTC month begins, the worker may claim a `FAILED` row whose
`error_code` is `ai_spend_cap_exceeded`. An operator can replay any `FAILED`
document with `stratum-dlq replay`, and a tenant can retry its own `FAILED`
document with `POST /v1/documents/{id}/retry`. Both return the row to `PENDING`
and queue a new outbox event in one transaction.
