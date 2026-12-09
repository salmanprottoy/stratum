from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import asyncpg
from pgvector import HalfVector
from pgvector.asyncpg import register_vector

from .errors import PermanentError


@dataclass(frozen=True)
class Claim:
    kind: Literal["claimed", "skip", "missing", "in_progress"]
    status: str | None = None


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
        """Move PENDING (or an expired PROCESSING lease) to PROCESSING.

        Only the worker that changes the row may process it. A fresh
        PROCESSING row is another worker's job.
        """
        async with self.pool.acquire() as connection:
            claimed = await connection.fetchval(
                """
                UPDATE documents
                   SET status = 'PROCESSING',
                       processing_started_at = NOW(),
                       error_code = NULL
                 WHERE id = $1
                   AND tenant_id = $2
                   AND (
                        status = 'PENDING'
                        OR (status = 'PROCESSING'
                            AND processing_started_at < NOW() - make_interval(secs => $3))
                   )
                RETURNING id
                """,
                document_id,
                tenant_id,
                self.lease_seconds,
            )
            if claimed is not None:
                return Claim("claimed", "PROCESSING")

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

    async def release(self, document_id: UUID, tenant_id: UUID) -> None:
        """Return a claimed document to PENDING after a retryable failure.

        The retry message is published after this call, so the next attempt
        can claim the row at once. A row another worker already indexed or
        failed is left alone.
        """
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE documents
                   SET status = 'PENDING',
                       processing_started_at = NULL,
                       error_code = NULL
                 WHERE id = $1 AND tenant_id = $2 AND status = 'PROCESSING'
                """,
                document_id,
                tenant_id,
            )

    async def complete(
        self,
        document_id: UUID,
        tenant_id: UUID,
        chunks: list[tuple[int, str, list[float]]],
        metadata: dict,
    ) -> None:
        """Replace the chunk set and mark INDEXED in one transaction.

        Deleting first makes a redelivery idempotent: the same event always
        ends with exactly one chunk set.
        """
        entities = json.dumps(metadata.get("entities", []), default=str)
        rows = [
            (tenant_id, document_id, index, text, HalfVector(embedding), entities)
            for index, text, embedding in chunks
        ]
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                observed = await connection.fetchval(
                    "SELECT 1 FROM documents WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                    document_id,
                    tenant_id,
                )
                if observed is None:
                    raise PermanentError("document_not_found")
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
                           extracted_meta = $3::jsonb
                     WHERE id = $1 AND tenant_id = $2
                    """,
                    document_id,
                    tenant_id,
                    json.dumps(metadata, default=str),
                )

    async def fail(self, document_id: UUID, tenant_id: UUID, error_code: str) -> None:
        async with self.pool.acquire() as connection:
            await connection.execute(
                """
                UPDATE documents
                   SET status = 'FAILED',
                       processing_started_at = NULL,
                       error_code = $3
                 WHERE id = $1 AND tenant_id = $2
                   AND status <> 'INDEXED'
                """,
                document_id,
                tenant_id,
                error_code,
            )
