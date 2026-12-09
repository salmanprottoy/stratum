# ADR-009: Split search latency from provider latency

**Status:** Accepted

## Context

The plan sets a p95 search SLO below 200 ms. A hybrid search request embeds the
query first, which calls an external provider. That call alone can take
hundreds of milliseconds and is outside the service's control.

## Decision

Split the objective in two:

- The API signal is `search_request_duration_seconds`: validation, the two
  database arms, fusion and serialization. v0.1.0 records this signal.
- The provider signal is the time inside the embedding call. It is a separate
  objective per deployment. Recording it as `embedding_provider_duration_seconds`
  is the next instrumentation ticket; until then, the provider SLO is measured
  at the provider, not here.

The 200 ms objective applies to the API signal only.

## Consequences

- A breach of the 200 ms objective points at the API or database, never at the
  provider.
- Local `EMBEDDING_PROVIDER=fake` keeps the API signal honest and fast.
- A future cache for repeated queries reduces provider time without hiding it.
- The dashboard shows the API series now; the provider series is added with its
  instrumentation ticket.
