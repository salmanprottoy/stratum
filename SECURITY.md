# Security

## Reporting

Report vulnerabilities privately to the maintainers. Do not open a public issue
for a suspected tenant-isolation or credential problem. Include the affected
endpoint, a reproduction, and the impact.

## Tenant isolation

- Every document, chunk and search query is scoped with
  `WHERE tenant_id = $1`. The API key middleware resolves the tenant before any
  handler runs.
- A cross-tenant read returns `404`, never `403`, so the API does not confirm
  that a document exists.
- Integration tests cover cross-tenant reads and searches.
- Chunks are deleted and re-inserted inside one transaction when a document is
  reprocessed. A redelivered event cannot create a second chunk set.

## Credentials

- Generated API keys are 32 random bytes (256 bits). They are stored as
  SHA-256 digests in `tenant_api_keys` for a fast, deterministic lookup. This is
  not password storage; a slow hash is unnecessary at this entropy. The
  plaintext is printed once by `seed` and never persisted. Do not register a
  human-chosen key outside local demos.
- Local Azurite uses the public emulator key. It is not a secret.
- Azure deployments use Workload Identity (OIDC). No connection strings are
  mounted into pods. `DefaultAzureCredential` is used in Go and Python, and KEDA
  uses `TriggerAuthentication` with `provider: azure-workload`.
- Terraform creates one user-assigned identity per service with the narrowest
  built-in role.

## Failure handling

- Outbox publication is at-least-once. Consumers must be idempotent. The worker
  claims only `PENDING` rows and replaces chunks transactionally.
- A poison document gets a stable error code, a `FAILED` row, and a dead-letter
  message. It never spins forever.
- The blob is written before the database commit. A failed insert triggers a
  compensating delete. A crash between the two leaves an orphan blob; it is
  unreachable because no document row references it. A sweeper is future work.

## Known gaps for a production review

- No rate limiting per tenant yet.
- No request-body virus scanning.
- The local Grafana is anonymous with the default password.
- The v0.1.0 threat model does not include a malicious broker.
