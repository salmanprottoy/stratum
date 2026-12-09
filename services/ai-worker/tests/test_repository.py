from __future__ import annotations

import hashlib
import json
import os
from uuid import uuid4

import asyncpg
import pytest

from stratum_worker.consumer import WorkerLoop
from stratum_worker.pipeline import Pipeline
from stratum_worker.providers import Metadata
from stratum_worker.repository import Repository
from tests.fakes import FakeBlobs, FakeDelivery, FakeEmbedder, FakeExtractor, make_event

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is not set; start docker compose to run integration tests",
)


async def seed_document(dsn: str) -> tuple:
    tenant_id = uuid4()
    document_id = uuid4()
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            "INSERT INTO tenants (id, slug) VALUES ($1, $2)", tenant_id, f"t-{tenant_id}"
        )
        await connection.execute(
            """
            INSERT INTO documents
                (id, tenant_id, idempotency_key, filename, content_type, byte_size,
                 content_sha256, blob_uri, status)
            VALUES ($1, $2, $3, 'a.txt', 'text/plain', 5, $4, 'az://documents/a.txt', 'PENDING')
            """,
            document_id,
            tenant_id,
            f"idem-{document_id}",
            hashlib.sha256(b"hello").hexdigest(),
        )
    finally:
        await connection.close()
    return tenant_id, document_id


async def test_claim_complete_and_duplicate_delivery() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        first = await repo.claim(document_id, tenant_id)
        assert first.kind == "claimed"

        second = await repo.claim(document_id, tenant_id)
        assert second.kind == "in_progress"

        await repo.complete(
            document_id,
            tenant_id,
            [(0, "hello world", [0.1] * 1536), (1, "second chunk", [0.2] * 1536)],
            {"title": "hello", "entities": ["Acme"]},
        )

        duplicate = await repo.claim(document_id, tenant_id)
        assert duplicate.kind == "skip"
        assert duplicate.status == "INDEXED"

        connection = await asyncpg.connect(dsn)
        try:
            count = await connection.fetchval(
                "SELECT count(*) FROM document_chunks WHERE document_id = $1", document_id
            )
            status = await connection.fetchval(
                "SELECT status FROM documents WHERE id = $1", document_id
            )
        finally:
            await connection.close()
        assert count == 2
        assert status == "INDEXED"
    finally:
        await repo.close()


async def test_retry_replaces_the_chunk_set() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        await repo.claim(document_id, tenant_id)
        await repo.complete(document_id, tenant_id, [(0, "first", [0.1] * 1536)], {})
        await repo.complete(
            document_id, tenant_id, [(0, "second", [0.2] * 1536)], {"entities": ["Acme"]}
        )

        connection = await asyncpg.connect(dsn)
        try:
            rows = await connection.fetch(
                "SELECT chunk_index, content, entities FROM document_chunks WHERE document_id = $1",
                document_id,
            )
        finally:
            await connection.close()
        assert len(rows) == 1
        assert rows[0]["content"] == "second"
        assert json.loads(rows[0]["entities"]) == ["Acme"]
    finally:
        await repo.close()


async def test_fail_marks_the_document() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        await repo.claim(document_id, tenant_id)
        await repo.fail(document_id, tenant_id, "pdf_parse_failed")

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code FROM documents WHERE id = $1", document_id
            )
        finally:
            await connection.close()
        assert row["status"] == "FAILED"
        assert row["error_code"] == "pdf_parse_failed"
    finally:
        await repo.close()


class DeletingMetadata:
    """Removes the claimed document while the pipeline is still working."""

    def __init__(self, dsn: str, document_id, tenant_id) -> None:
        self.dsn = dsn
        self.document_id = document_id
        self.tenant_id = tenant_id

    async def extract(self, text: str) -> Metadata:
        connection = await asyncpg.connect(self.dsn)
        try:
            await connection.execute(
                "DELETE FROM documents WHERE id = $1 AND tenant_id = $2",
                self.document_id,
                self.tenant_id,
            )
        finally:
            await connection.close()
        return Metadata(title="Invoice", summary="deleted mid-flight", entities=["Invoice"])


async def test_deleted_during_processing_is_dead_lettered_and_worker_continues() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    other_tenant_id, other_document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        pipeline = Pipeline(
            repo=repo,
            blobs=FakeBlobs(b"hello"),
            extractor=FakeExtractor(),
            embedder=FakeEmbedder(vectors=[[0.01] * 1536]),
            metadata=DeletingMetadata(dsn, document_id, tenant_id),
            chunk_size=100,
            chunk_overlap=10,
        )
        worker = WorkerLoop(
            pipeline=pipeline,
            repo=repo,
            max_attempts=3,
            retry_base_seconds=0.01,
        )

        deleted = FakeDelivery(
            make_event(b"hello", tenant_id=tenant_id, document_id=str(document_id))
        )
        await worker.handle(deleted)

        assert deleted.dead == "document_not_found"
        assert deleted.retried is None
        assert not deleted.acked

        other = FakeDelivery(
            make_event(b"hello", tenant_id=other_tenant_id, document_id=str(other_document_id))
        )
        await worker.handle(other)
        assert other.acked
        assert other.dead is None
        assert other.retried is None

        connection = await asyncpg.connect(dsn)
        try:
            assert await connection.fetchval(
                "SELECT count(*) FROM documents WHERE id = $1", document_id
            ) == 0
            assert await connection.fetchval(
                "SELECT count(*) FROM document_chunks WHERE document_id = $1", document_id
            ) == 0
            status = await connection.fetchval(
                "SELECT status FROM documents WHERE id = $1", other_document_id
            )
            chunks = await connection.fetchval(
                "SELECT count(*) FROM document_chunks WHERE document_id = $1",
                other_document_id,
            )
        finally:
            await connection.close()
        assert status == "INDEXED"
        assert chunks >= 1
    finally:
        await repo.close()
