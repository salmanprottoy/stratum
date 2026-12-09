# ADR-008: PgBouncer transaction pooling with prepared statements

**Status:** Accepted

## Context

PgBouncer in transaction mode multiplexes server connections. Protocol-level
prepared statements used to break because they are tied to a server connection.
Both clients prepare statements by default.

## Decision

- Pin PgBouncer >= 1.21 and set `MAX_PREPARED_STATEMENTS=200`
  (`max_prepared_statements`), which tracks prepared statements across the
  pool.
- pgx keeps its cached-statement mode. Do **not** switch Go to
  `simple_protocol`; that hides the problem instead of testing the real path.
- asyncpg sets `statement_cache_size=0`. That is the supported way to use
  asyncpg behind transaction pooling.
- Migrations connect directly to PostgreSQL, not through PgBouncer, because
  DDL and advisory locks do not belong in a transaction pool.

## Consequences

- The integration suite has a test that connects through PgBouncer and runs a
  real search.
- A PgBouncer image without `max_prepared_statements` fails fast instead of
  intermittently.
- Changing a column type can leave stale plans; recycle PgBouncer connections
  after such a migration.
