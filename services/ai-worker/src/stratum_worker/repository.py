from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

import asyncpg
from pgvector import HalfVector
from pgvector.asyncpg import register_vector

from .errors import PermanentError
from .events import EVENT_TYPE, SCHEMA_VERSION
from .spend import AI_SPEND_CAP_EXCEEDED


@dataclass(frozen=True)
class Claim:
    kind: Literal["claimed", "skip", "missing", "in_progress"]
    status: str | None = None
    token: UUID | None = None


class Repository:
    def __init__(self, pool: asyncpg.Pool, lease_seconds: int = 600) -> None:
        self.pool = pool
        self.lease_seconds = lease_seconds

    @classmethod
    async def connect(cls, dsn: str, lease_seconds: int = 600) -> Repository:
        async def init(connection: asyncpg.Connection) -> None:
            await register_vector(connection)

        pool = await asyncpg.create_pool(
            dsn=dsn,
            min_size=1,
            max_size=5,
            statement_cache_size=0,  # PgBouncer transaction mode (ADR-008)
            init=init,
            command_timeout=30,
        )
        return cls(pool, lease_seconds)

    async def close(self) -> None:
        await self.pool.close()

    async def claim(self, document_id: UUID, tenant_id: UUID) -> Claim:
        """Move PENDING, an expired PROCESSING lease, or a cap-failed FAILED
        document to PROCESSING.

        Only the worker that changes the row may process it. A fresh
        PROCESSING row is another worker's job. A document marked FAILED with
        ai_spend_cap_exceeded can be reclaimed after the budget is restored so
        an operator can resubmit its dead-lettered event.
        """
        claim_token = uuid4()
        async with self.pool.acquire() as connection:
            claimed_token = await connection.fetchval(
                """
                UPDATE documents
                   SET status = 'PROCESSING',
                       processing_started_at = NOW(),
                       error_code = NULL,
                       claim_token = $5
                 WHERE id = $1
                   AND tenant_id = $2
                   AND (
                        status = 'PENDING'
                        OR (status = 'PROCESSING'
                            AND processing_started_at < NOW() - make_interval(secs => $3))
                        OR (status = 'FAILED'
                            AND error_code = $4)
                   )
                RETURNING claim_token
                """,
                document_id,
                tenant_id,
                self.lease_seconds,
                AI_SPEND_CAP_EXCEEDED,
                claim_token,
            )
            if claimed_token is not None:
                return Claim("claimed", "PROCESSING", token=claimed_token)

            status = await connection.fetchval(
                "SELECT status FROM documents WHERE id = $1 AND tenant_id = $2",
                document_id,
                tenant_id,
            )
            if status is None:
                return Claim("missing")
            if status in {"INDEXED", "FAILED"}:
                return Claim("skip", status)
            return Claim("in_progress", status)

    async def release(
        self, document_id: UUID, tenant_id: UUID, claim_token: UUID
    ) -> bool:
        """Return a claimed document to PENDING after a retryable failure.

        The retry message is published after this call, so the next attempt
        can claim the row at once. A row another worker already reclaimed,
        reset, indexed or failed is left alone.
        """
        async with self.pool.acquire() as connection:
            released = await connection.fetchval(
                """
                UPDATE documents
                   SET status = 'PENDING',
                       processing_started_at = NULL,
                       error_code = NULL,
                       claim_token = NULL
                 WHERE id = $1
                   AND tenant_id = $2
                   AND status = 'PROCESSING'
                   AND claim_token = $3
                RETURNING id
                """,
                document_id,
                tenant_id,
                claim_token,
            )
            return released is not None

    async def complete(
        self,
        document_id: UUID,
        tenant_id: UUID,
        chunks: list[tuple[int, str, list[float]]],
        metadata: dict,
        claim_token: UUID,
    ) -> bool:
        """Replace the chunk set and mark INDEXED in one transaction.

        Deleting first makes a redelivery idempotent: the same event always
        ends with exactly one chunk set. Returns False without mutating chunks
        or status if the claim token is no longer the active owner.
        """
        entities = json.dumps(metadata.get("entities", []), default=str)
        rows = [
            (tenant_id, document_id, index, text, HalfVector(embedding), entities)
            for index, text, embedding in chunks
        ]
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    """
                    SELECT status, claim_token
                      FROM documents
                     WHERE id = $1 AND tenant_id = $2
                     FOR UPDATE
                    """,
                    document_id,
                    tenant_id,
                )
                if row is None:
                    raise PermanentError("document_not_found")
                if row["status"] != "PROCESSING" or row["claim_token"] != claim_token:
                    return False
                await connection.execute(
                    "DELETE FROM document_chunks WHERE document_id = $1 AND tenant_id = $2",
                    document_id,
                    tenant_id,
                )
                await connection.executemany(
                    """
                    INSERT INTO document_chunks
                        (tenant_id, document_id, chunk_index, content, embedding, entities)
                    VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                    """,
                    rows,
                )
                await connection.execute(
                    """
                    UPDATE documents
                       SET status = 'INDEXED',
                           processing_started_at = NULL,
                           error_code = NULL,
                           claim_token = NULL,
                           extracted_meta = $3::jsonb
                     WHERE id = $1
                       AND tenant_id = $2
                       AND status = 'PROCESSING'
                       AND claim_token = $4
                    """,
                    document_id,
                    tenant_id,
                    json.dumps(metadata, default=str),
                    claim_token,
                )
                return True

    async def requeue(
        self,
        document_id: UUID,
        tenant_id: UUID,
        correlation_id: str,
        trace_parent: str | None,
        payload: bytes,
    ) -> bool:
        """Return a FAILED document to PENDING and queue a new outbox event.

        The row lock and the insert share one transaction. A worker that tries
        to claim the row waits, then sees PENDING only after the event exists.
        If the transaction rolls back, the row stays FAILED. Only a FAILED row
        changes, and an unknown or cross-tenant ID inserts nothing.
        """
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                status = await connection.fetchval(
                    "SELECT status FROM documents WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                    document_id,
                    tenant_id,
                )
                if status != "FAILED":
                    return False
                await connection.execute(
                    """
                    UPDATE documents
                       SET status = 'PENDING',
                           processing_started_at = NULL,
                           error_code = NULL,
                           claim_token = NULL
                     WHERE id = $1 AND tenant_id = $2
                    """,
                    document_id,
                    tenant_id,
                )
                await connection.execute(
                    """
                    INSERT INTO outbox_events
                        (tenant_id, event_type, correlation_id, trace_parent, payload)
                    VALUES ($1, $2, $3, $4, $5::jsonb)
                    """,
                    tenant_id,
                    EVENT_TYPE,
                    correlation_id,
                    trace_parent or "",
                    payload.decode("utf-8"),
                )
                return True

    async def requeue_stale(self, limit: int = 100) -> int:
        """Return expired PROCESSING documents to PENDING with a new event.

        A crash can leave a row PROCESSING until its lease ends. The row lock,
        status reset and outbox insert share one transaction, so every reset
        has an event. SKIP LOCKED lets worker replicas sweep concurrently
        without taking the same row.
        """
        if limit < 1:
            raise ValueError("limit must be at least 1")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                rows = await connection.fetch(
                    """
                    SELECT id, tenant_id, filename, content_type, byte_size,
                           content_sha256, blob_uri
                      FROM documents
                     WHERE status = 'PROCESSING'
                       AND processing_started_at
                           < NOW() - make_interval(secs => $1)
                     ORDER BY processing_started_at ASC
                     LIMIT $2
                     FOR UPDATE SKIP LOCKED
                    """,
                    self.lease_seconds,
                    limit,
                )
                for row in rows:
                    event_id = uuid4()
                    event = {
                        "event_id": str(event_id),
                        "event_type": EVENT_TYPE,
                        "schema_version": SCHEMA_VERSION,
                        "tenant_id": str(row["tenant_id"]),
                        "correlation_id": f"lease-sweep:{row['id']}",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "payload": {
                            "document_id": str(row["id"]),
                            "blob_uri": row["blob_uri"],
                            "filename": row["filename"],
                            "content_type": row["content_type"],
                            "byte_size": row["byte_size"],
                            "content_sha256": row["content_sha256"],
                        },
                    }
                    await connection.execute(
                        """
                        UPDATE documents
                           SET status = 'PENDING',
                               processing_started_at = NULL,
                               error_code = NULL,
                               claim_token = NULL
                         WHERE id = $1 AND tenant_id = $2
                           AND status = 'PROCESSING'
                        """,
                        row["id"],
                        row["tenant_id"],
                    )
                    await connection.execute(
                        """
                        INSERT INTO outbox_events
                            (id, tenant_id, event_type, correlation_id, trace_parent, payload)
                        VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                        """,
                        event_id,
                        row["tenant_id"],
                        EVENT_TYPE,
                        event["correlation_id"],
                        "",
                        json.dumps(event),
                    )
                return len(rows)

    async def reserve_ai_spend(
        self,
        tenant_id: UUID,
        period_start: date,
        amount_micros: int,
        cap_micros: int,
    ) -> bool:
        """Atomically reserve estimated spend if the month stays under cap."""
        if amount_micros < 0 or cap_micros < 0:
            raise ValueError("spend amounts must be non-negative")
        if amount_micros == 0:
            return True
        if amount_micros > cap_micros:
            return False
        async with self.pool.acquire() as connection:
            spent = await connection.fetchval(
                """
                INSERT INTO tenant_ai_spend
                    (tenant_id, period_start, spent_microdollars)
                SELECT $1::uuid, $2::date, $3::bigint
                 WHERE $3::bigint <= $4::bigint
                ON CONFLICT (tenant_id, period_start) DO UPDATE
                   SET spent_microdollars = tenant_ai_spend.spent_microdollars
                                            + EXCLUDED.spent_microdollars,
                       updated_at = NOW()
                 WHERE tenant_ai_spend.spent_microdollars
                       + EXCLUDED.spent_microdollars <= $4
                RETURNING spent_microdollars
                """,
                tenant_id,
                period_start,
                amount_micros,
                cap_micros,
            )
        return spent is not None

    async def settle_ai_spend(
        self,
        tenant_id: UUID,
        period_start: date,
        reserved_micros: int,
        actual_micros: int,
    ) -> None:
        """Replace a reservation with the provider's actual token cost."""
        if reserved_micros < 0 or actual_micros < 0:
            raise ValueError("spend amounts must be non-negative")
        if reserved_micros == 0 and actual_micros == 0:
            return
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE tenant_ai_spend
                   SET spent_microdollars = GREATEST(
                           spent_microdollars - $3 + $4, 0
                       ),
                       updated_at = NOW()
                 WHERE tenant_id = $1 AND period_start = $2
                """,
                tenant_id,
                period_start,
                reserved_micros,
                actual_micros,
            )

    async def fail(
        self, document_id: UUID, tenant_id: UUID, error_code: str, claim_token: UUID
    ) -> bool:
        """Mark a claimed document FAILED only if claim_token still owns it."""
        async with self.pool.acquire() as connection:
            failed = await connection.fetchval(
                """
                UPDATE documents
                   SET status = 'FAILED',
                       processing_started_at = NULL,
                       error_code = $3,
                       claim_token = NULL
                 WHERE id = $1
                   AND tenant_id = $2
                   AND status = 'PROCESSING'
                   AND claim_token = $4
                RETURNING id
                """,
                document_id,
                tenant_id,
                error_code,
                claim_token,
            )
            return failed is not None
