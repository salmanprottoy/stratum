from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import date, datetime, timezone
from uuid import uuid4

import asyncpg
import pytest

from stratum_worker.consumer import WorkerLoop
from stratum_worker.events import parse_document_uploaded
from stratum_worker.pipeline import Pipeline
from stratum_worker.providers import Metadata
from stratum_worker.repository import Repository
from stratum_worker.spend import Pricing
from tests.fakes import (
    FakeBlobs,
    FakeDelivery,
    FakeEmbedder,
    FakeExtractor,
    FakeMetadata,
    make_event,
)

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


async def mark_failed(dsn: str, document_id, error_code: str = "blob_unavailable") -> None:
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            """
            UPDATE documents
               SET status = 'FAILED', error_code = $2, processing_started_at = NOW()
             WHERE id = $1
            """,
            document_id,
            error_code,
        )
    finally:
        await connection.close()


async def mark_processing(dsn: str, document_id, seconds_ago: int) -> None:
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            """
            UPDATE documents
               SET status = 'PROCESSING',
                   processing_started_at = NOW() - make_interval(secs => $2)
             WHERE id = $1
            """,
            document_id,
            seconds_ago,
        )
    finally:
        await connection.close()


async def set_status(dsn: str, document_id, status: str) -> None:
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            """
            UPDATE documents
               SET status = $2,
                   processing_started_at = NOW() - INTERVAL '601 seconds'
             WHERE id = $1
            """,
            document_id,
            status,
        )
    finally:
        await connection.close()


async def clear_expired_processing(dsn: str) -> None:
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            """
            DELETE FROM documents
             WHERE status = 'PROCESSING'
               AND processing_started_at < NOW() - INTERVAL '600 seconds'
            """
        )
    finally:
        await connection.close()


async def delete_tenants(dsn: str, tenant_ids: list) -> None:
    if not tenant_ids:
        return
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            "DELETE FROM outbox_events WHERE tenant_id = ANY($1::uuid[])",
            tenant_ids,
        )
        await connection.execute(
            "DELETE FROM tenants WHERE id = ANY($1::uuid[])", tenant_ids
        )
    finally:
        await connection.close()


async def test_requeue_stale_resets_expired_processing_and_queues_one_event() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    await clear_expired_processing(dsn)
    tenant_id, document_id = await seed_document(dsn)
    fresh_tenant_id, fresh_document_id = await seed_document(dsn)
    pending_tenant_id, pending_document_id = await seed_document(dsn)
    indexed_tenant_id, indexed_document_id = await seed_document(dsn)
    failed_tenant_id, failed_document_id = await seed_document(dsn)
    tenant_ids = [
        tenant_id,
        fresh_tenant_id,
        pending_tenant_id,
        indexed_tenant_id,
        failed_tenant_id,
    ]
    await mark_processing(dsn, document_id, 601)
    await mark_processing(dsn, fresh_document_id, 5)
    await set_status(dsn, indexed_document_id, "INDEXED")
    await set_status(dsn, failed_document_id, "FAILED")
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        assert await repo.requeue_stale(limit=10) == 1
        assert await repo.requeue_stale(limit=10) == 0

        connection = await asyncpg.connect(dsn)
        try:
            expired = await connection.fetchrow(
                """
                SELECT status, error_code, processing_started_at
                  FROM documents WHERE id = $1
                """,
                document_id,
            )
            fresh = await connection.fetchrow(
                """
                SELECT status, processing_started_at
                  FROM documents WHERE id = $1
                """,
                fresh_document_id,
            )
            pending = await connection.fetchrow(
                "SELECT status FROM documents WHERE id = $1",
                pending_document_id,
            )
            indexed = await connection.fetchrow(
                "SELECT status FROM documents WHERE id = $1",
                indexed_document_id,
            )
            failed = await connection.fetchrow(
                "SELECT status FROM documents WHERE id = $1",
                failed_document_id,
            )
            queued = await connection.fetch(
                """
                SELECT tenant_id, payload, correlation_id, trace_parent, published_at
                  FROM outbox_events
                 WHERE tenant_id = ANY($1::uuid[])
                """,
                [
                    tenant_id,
                    fresh_tenant_id,
                    pending_tenant_id,
                    indexed_tenant_id,
                    failed_tenant_id,
                ],
            )
        finally:
            await connection.close()

        assert expired["status"] == "PENDING"
        assert expired["error_code"] is None
        assert expired["processing_started_at"] is None
        assert fresh["status"] == "PROCESSING"
        assert fresh["processing_started_at"] is not None
        assert pending["status"] == "PENDING"
        assert indexed["status"] == "INDEXED"
        assert failed["status"] == "FAILED"
        assert len(queued) == 1
        event_row = queued[0]
        assert event_row["tenant_id"] == tenant_id
        assert event_row["correlation_id"] == f"lease-sweep:{document_id}"
        assert event_row["trace_parent"] == ""
        assert event_row["published_at"] is None

        event = parse_document_uploaded(event_row["payload"].encode())
        assert event.document_id == document_id
        assert event.tenant_id == tenant_id
        assert event.blob_uri == "az://documents/a.txt"
        assert event.filename == "a.txt"
        assert event.content_type == "text/plain"
        assert event.byte_size == 5
        assert event.content_sha256 == hashlib.sha256(b"hello").hexdigest()
    finally:
        await repo.close()
        await delete_tenants(dsn, tenant_ids)


async def test_requeue_stale_skips_a_row_locked_by_another_sweeper() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    await clear_expired_processing(dsn)
    tenant_id, document_id = await seed_document(dsn)
    await mark_processing(dsn, document_id, 601)
    repo = await Repository.connect(dsn, lease_seconds=600)
    locker = await asyncpg.connect(dsn)
    transaction = locker.transaction()
    active = False
    try:
        await transaction.start()
        active = True
        await locker.execute(
            "SELECT 1 FROM documents WHERE id = $1 FOR UPDATE", document_id
        )

        assert await repo.requeue_stale(limit=10) == 0

        check = await asyncpg.connect(dsn)
        try:
            assert await check.fetchval(
                "SELECT status FROM documents WHERE id = $1", document_id
            ) == "PROCESSING"
        finally:
            await check.close()

        await transaction.rollback()
        active = False
        assert await repo.requeue_stale(limit=10) == 1

        check = await asyncpg.connect(dsn)
        try:
            assert await check.fetchval(
                "SELECT status FROM documents WHERE id = $1", document_id
            ) == "PENDING"
            assert await check.fetchval(
                "SELECT count(*) FROM outbox_events WHERE tenant_id = $1",
                tenant_id,
            ) == 1
        finally:
            await check.close()
    finally:
        if active:
            await transaction.rollback()
        await locker.close()
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_requeue_stale_respects_the_batch_limit() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    await clear_expired_processing(dsn)
    first_tenant_id, first_document_id = await seed_document(dsn)
    second_tenant_id, second_document_id = await seed_document(dsn)
    tenant_ids = [first_tenant_id, second_tenant_id]
    await mark_processing(dsn, first_document_id, 601)
    await mark_processing(dsn, second_document_id, 601)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        assert await repo.requeue_stale(limit=1) == 1

        connection = await asyncpg.connect(dsn)
        try:
            statuses = await connection.fetch(
                "SELECT status FROM documents WHERE id = ANY($1::uuid[])",
                [first_document_id, second_document_id],
            )
            queued = await connection.fetchval(
                "SELECT count(*) FROM outbox_events "
                "WHERE tenant_id = ANY($1::uuid[])",
                tenant_ids,
            )
        finally:
            await connection.close()
        assert sorted(row["status"] for row in statuses) == [
            "PENDING",
            "PROCESSING",
        ]
        assert queued == 1

        assert await repo.requeue_stale(limit=1) == 1
        connection = await asyncpg.connect(dsn)
        try:
            statuses = await connection.fetch(
                "SELECT status FROM documents WHERE id = ANY($1::uuid[])",
                [first_document_id, second_document_id],
            )
            queued = await connection.fetchval(
                "SELECT count(*) FROM outbox_events "
                "WHERE tenant_id = ANY($1::uuid[])",
                tenant_ids,
            )
        finally:
            await connection.close()
        assert [row["status"] for row in statuses] == ["PENDING", "PENDING"]
        assert queued == 2
    finally:
        await repo.close()
        await delete_tenants(dsn, tenant_ids)


async def test_ai_spend_reservations_respect_the_cap_under_concurrency() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, _ = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    period = date(2026, 12, 1)
    try:
        results = await asyncio.gather(
            *(repo.reserve_ai_spend(tenant_id, period, 30, 100) for _ in range(10))
        )
        assert sum(results) == 3

        await repo.settle_ai_spend(tenant_id, period, 30, 10)
        assert await repo.reserve_ai_spend(tenant_id, period, 30, 100) is True
        assert await repo.reserve_ai_spend(tenant_id, period, 1, 100) is False
        assert await repo.reserve_ai_spend(tenant_id, date(2027, 1, 1), 100, 100) is True

        connection = await asyncpg.connect(dsn)
        try:
            spent = await connection.fetchval(
                "SELECT spent_microdollars FROM tenant_ai_spend "
                "WHERE tenant_id = $1 AND period_start = $2",
                tenant_id,
                period,
            )
        finally:
            await connection.close()
        assert spent == 100
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_ai_spend_first_reservation_enforces_the_monthly_cap() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, _ = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        assert await repo.reserve_ai_spend(tenant_id, date(2027, 1, 1), 1, 0) is False
        assert (
            await repo.reserve_ai_spend(tenant_id, date(2027, 2, 1), 101, 100)
            is False
        )
        assert (
            await repo.reserve_ai_spend(tenant_id, date(2027, 3, 1), 100, 100)
            is True
        )
        assert (
            await repo.reserve_ai_spend(tenant_id, date(2027, 3, 1), 1, 100)
            is False
        )

        connection = await asyncpg.connect(dsn)
        try:
            rows = await connection.fetch(
                """
                SELECT period_start, spent_microdollars
                  FROM tenant_ai_spend
                 WHERE tenant_id = $1
                 ORDER BY period_start
                """,
                tenant_id,
            )
        finally:
            await connection.close()
        assert [(row["period_start"], row["spent_microdollars"]) for row in rows] == [
            (date(2027, 3, 1), 100)
        ]
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_pipeline_ai_spend_cap_uses_the_real_ledger_with_zero_budget() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)

    class CountingEmbedder:
        def __init__(self) -> None:
            self.calls = 0

        async def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            return [[0.01] * 1536 for _ in texts]

    embedder = CountingEmbedder()
    try:
        pipeline = Pipeline(
            repo=repo,
            blobs=FakeBlobs(b"hello"),
            extractor=FakeExtractor("hello"),
            embedder=embedder,
            metadata=FakeMetadata(),
            chunk_size=100,
            chunk_overlap=10,
            pricing=Pricing(
                embedding_micros_per_million=1_000_000,
                monthly_budget_micros=0,
            ),
            clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
        )
        event = make_event(
            b"hello", tenant_id=tenant_id, document_id=str(document_id)
        )
        outcome = await pipeline.handle(event)

        assert outcome.action == "dead_letter"
        assert outcome.error_code == "ai_spend_cap_exceeded"
        assert embedder.calls == 0

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code FROM documents WHERE id = $1",
                document_id,
            )
            spend_rows = await connection.fetchval(
                "SELECT count(*) FROM tenant_ai_spend WHERE tenant_id = $1",
                tenant_id,
            )
        finally:
            await connection.close()
        assert row["status"] == "FAILED"
        assert row["error_code"] == "ai_spend_cap_exceeded"
        assert spend_rows == 0
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_claim_reclaims_a_cap_failed_document_after_budget_is_restored() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    other_tenant_id, other_document_id = await seed_document(dsn)
    await mark_failed(dsn, other_document_id, "pdf_parse_failed")
    repo = await Repository.connect(dsn, lease_seconds=600)
    event = make_event(
        b"hello", tenant_id=tenant_id, document_id=str(document_id)
    )
    try:
        failed_pipeline = Pipeline(
            repo=repo,
            blobs=FakeBlobs(b"hello"),
            extractor=FakeExtractor("hello"),
            embedder=FakeEmbedder(),
            metadata=FakeMetadata(),
            chunk_size=100,
            chunk_overlap=10,
            pricing=Pricing(
                embedding_micros_per_million=1_000_000,
                monthly_budget_micros=0,
            ),
            clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
        )
        failed = await failed_pipeline.handle(event)
        assert failed.action == "dead_letter"
        assert failed.error_code == "ai_spend_cap_exceeded"
        skipped = await repo.claim(other_document_id, other_tenant_id)
        assert skipped.kind == "skip"
        assert skipped.status == "FAILED"

        restored_pipeline = Pipeline(
            repo=repo,
            blobs=FakeBlobs(b"hello"),
            extractor=FakeExtractor("hello"),
            embedder=FakeEmbedder(vectors=[[0.01] * 1536]),
            metadata=FakeMetadata(),
            chunk_size=100,
            chunk_overlap=10,
            pricing=Pricing(
                embedding_micros_per_million=1_000_000,
                monthly_budget_micros=1_000,
            ),
            clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
        )
        recovered = await restored_pipeline.handle(event)
        assert recovered.action == "ack"

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code FROM documents WHERE id = $1",
                document_id,
            )
        finally:
            await connection.close()
        assert row["status"] == "INDEXED"
        assert row["error_code"] is None
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id, other_tenant_id])


async def test_claim_complete_and_duplicate_delivery() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        first = await repo.claim(document_id, tenant_id)
        assert first.kind == "claimed"
        assert first.token is not None

        second = await repo.claim(document_id, tenant_id)
        assert second.kind == "in_progress"

        assert await repo.complete(
            document_id,
            tenant_id,
            [(0, "hello world", [0.1] * 1536), (1, "second chunk", [0.2] * 1536)],
            {"title": "hello", "entities": ["Acme"]},
            first.token,
        ) is True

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
        await delete_tenants(dsn, [tenant_id])


async def test_retry_replaces_the_chunk_set() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        first = await repo.claim(document_id, tenant_id)
        assert first.token is not None
        assert await repo.complete(
            document_id, tenant_id, [(0, "first", [0.1] * 1536)], {}, first.token
        ) is True

        await set_status(dsn, document_id, "PENDING")
        second = await repo.claim(document_id, tenant_id)
        assert second.token is not None
        assert second.token != first.token
        assert await repo.complete(
            document_id,
            tenant_id,
            [(0, "second", [0.2] * 1536)],
            {"entities": ["Acme"]},
            second.token,
        ) is True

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
        await delete_tenants(dsn, [tenant_id])


async def test_fail_marks_the_document() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        claim = await repo.claim(document_id, tenant_id)
        assert claim.token is not None
        assert await repo.fail(
            document_id, tenant_id, "pdf_parse_failed", claim.token
        ) is True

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
        await delete_tenants(dsn, [tenant_id])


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


async def test_requeue_returns_a_failed_document_to_pending_and_queues_the_event() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    await mark_failed(dsn, document_id)
    payload = b'{"payload":{"document_id":"replay"}}'
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        assert await repo.requeue(document_id, tenant_id, "corr-1", "", payload) is True

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                """
                SELECT status, error_code, processing_started_at
                  FROM documents WHERE id = $1
                """,
                document_id,
            )
            queued = await connection.fetch(
                """
                SELECT payload, correlation_id, published_at
                  FROM outbox_events WHERE tenant_id = $1
                """,
                tenant_id,
            )
        finally:
            await connection.close()
        assert row["status"] == "PENDING"
        assert row["error_code"] is None
        assert row["processing_started_at"] is None
        assert len(queued) == 1
        assert queued[0]["correlation_id"] == "corr-1"
        assert queued[0]["published_at"] is None
        assert json.loads(queued[0]["payload"]) == json.loads(payload)

        assert await repo.requeue(document_id, tenant_id, "corr-2", "", payload) is False
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_requeue_is_tenant_scoped() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    other_tenant_id, _ = await seed_document(dsn)
    await mark_failed(dsn, document_id)
    payload = b'{"payload":{"document_id":"replay"}}'
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        assert (
            await repo.requeue(document_id, other_tenant_id, "corr-1", "", payload)
            is False
        )

        connection = await asyncpg.connect(dsn)
        try:
            status = await connection.fetchval(
                "SELECT status FROM documents WHERE id = $1", document_id
            )
            queued = await connection.fetchval(
                "SELECT count(*) FROM outbox_events WHERE tenant_id = $1", tenant_id
            )
        finally:
            await connection.close()
        assert status == "FAILED"
        assert queued == 0

        assert await repo.requeue(document_id, tenant_id, "corr-1", "", payload) is True
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id, other_tenant_id])


async def test_requeue_keeps_an_indexed_document() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        claim = await repo.claim(document_id, tenant_id)
        assert claim.token is not None
        assert await repo.complete(
            document_id, tenant_id, [(0, "hello", [0.1] * 1536)], {}, claim.token
        ) is True

        assert await repo.requeue(document_id, tenant_id, "corr-1", "", b"{}") is False

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code FROM documents WHERE id = $1", document_id
            )
            queued = await connection.fetchval(
                "SELECT count(*) FROM outbox_events WHERE tenant_id = $1", tenant_id
            )
        finally:
            await connection.close()
        assert row["status"] == "INDEXED"
        assert row["error_code"] is None
        assert queued == 0
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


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
        await delete_tenants(dsn, [tenant_id, other_tenant_id])


class SupersededBySuccessorMetadata:
    """Expires the current lease and lets a successor worker complete first."""

    def __init__(self, dsn: str, repo: Repository, document_id, tenant_id) -> None:
        self.dsn = dsn
        self.repo = repo
        self.document_id = document_id
        self.tenant_id = tenant_id

    async def extract(self, text: str) -> Metadata:
        await mark_processing(self.dsn, self.document_id, 601)
        successor = await self.repo.claim(self.document_id, self.tenant_id)
        assert successor.kind == "claimed"
        assert successor.token is not None
        assert await self.repo.complete(
            self.document_id,
            self.tenant_id,
            [(0, "winner chunk", [0.2] * 1536)],
            {"title": "Winner", "entities": ["Winner"]},
            successor.token,
        ) is True
        return Metadata(title="Stale", summary="should be ignored", entities=["Stale"])


async def test_stale_complete_cannot_overwrite_reclaimed_document_or_chunks() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        worker1 = await repo.claim(document_id, tenant_id)
        assert worker1.token is not None
        await mark_processing(dsn, document_id, 601)

        worker2 = await repo.claim(document_id, tenant_id)
        assert worker2.kind == "claimed"
        assert worker2.token is not None
        assert worker2.token != worker1.token

        assert await repo.complete(
            document_id,
            tenant_id,
            [(0, "winner", [0.2] * 1536)],
            {"title": "winner"},
            worker2.token,
        ) is True

        assert await repo.complete(
            document_id,
            tenant_id,
            [(0, "stale", [0.1] * 1536)],
            {"title": "stale"},
            worker1.token,
        ) is False

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, claim_token, extracted_meta FROM documents WHERE id = $1",
                document_id,
            )
            contents = [
                r["content"]
                for r in await connection.fetch(
                    "SELECT content FROM document_chunks WHERE document_id = $1 ORDER BY chunk_index",
                    document_id,
                )
            ]
        finally:
            await connection.close()
        assert row["status"] == "INDEXED"
        assert row["claim_token"] is None
        assert json.loads(row["extracted_meta"]) == {"title": "winner"}
        assert contents == ["winner"]
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_stale_complete_rejected_after_requeue_stale() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        worker1 = await repo.claim(document_id, tenant_id)
        assert worker1.token is not None
        await mark_processing(dsn, document_id, 601)

        assert await repo.requeue_stale(limit=10) == 1
        assert await repo.complete(
            document_id,
            tenant_id,
            [(0, "stale", [0.1] * 1536)],
            {"title": "stale"},
            worker1.token,
        ) is False

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, claim_token FROM documents WHERE id = $1", document_id
            )
            chunks = await connection.fetchval(
                "SELECT count(*) FROM document_chunks WHERE document_id = $1", document_id
            )
        finally:
            await connection.close()
        assert row["status"] == "PENDING"
        assert row["claim_token"] is None
        assert chunks == 0
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_stale_fail_and_release_rejected_after_reclaim_or_requeue() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        worker1 = await repo.claim(document_id, tenant_id)
        assert worker1.token is not None
        await mark_processing(dsn, document_id, 601)

        worker2 = await repo.claim(document_id, tenant_id)
        assert worker2.kind == "claimed"
        assert worker2.token is not None
        assert worker2.token != worker1.token

        assert await repo.fail(document_id, tenant_id, "stale_err", worker1.token) is False
        assert await repo.release(document_id, tenant_id, worker1.token) is False

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code, claim_token FROM documents WHERE id = $1",
                document_id,
            )
        finally:
            await connection.close()
        assert row["status"] == "PROCESSING"
        assert row["error_code"] is None
        assert row["claim_token"] == worker2.token

        assert await repo.fail(document_id, tenant_id, "real_err", worker2.token) is True
        assert await repo.requeue(document_id, tenant_id, "corr-retry", "", b"{}") is True
        assert await repo.fail(document_id, tenant_id, "stale_err", worker2.token) is False

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code, claim_token FROM documents WHERE id = $1",
                document_id,
            )
        finally:
            await connection.close()
        assert row["status"] == "PENDING"
        assert row["error_code"] is None
        assert row["claim_token"] is None
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])


async def test_pipeline_stale_worker_race_does_not_clobber_successor() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    tenant_id, document_id = await seed_document(dsn)
    repo = await Repository.connect(dsn, lease_seconds=600)
    try:
        pipeline = Pipeline(
            repo=repo,
            blobs=FakeBlobs(b"hello"),
            extractor=FakeExtractor(),
            embedder=FakeEmbedder(vectors=[[0.01] * 1536]),
            metadata=SupersededBySuccessorMetadata(dsn, repo, document_id, tenant_id),
            chunk_size=100,
            chunk_overlap=10,
        )
        delivery = FakeDelivery(
            make_event(b"hello", tenant_id=tenant_id, document_id=str(document_id))
        )
        await WorkerLoop(pipeline=pipeline, repo=repo).handle(delivery)

        assert delivery.acked is True
        assert delivery.dead is None
        assert delivery.retried is None

        connection = await asyncpg.connect(dsn)
        try:
            row = await connection.fetchrow(
                "SELECT status, error_code, claim_token, extracted_meta FROM documents WHERE id = $1",
                document_id,
            )
            contents = [
                r["content"]
                for r in await connection.fetch(
                    "SELECT content FROM document_chunks WHERE document_id = $1 ORDER BY chunk_index",
                    document_id,
                )
            ]
        finally:
            await connection.close()
        assert row["status"] == "INDEXED"
        assert row["error_code"] is None
        assert row["claim_token"] is None
        assert json.loads(row["extracted_meta"])["title"] == "Winner"
        assert contents == ["winner chunk"]
    finally:
        await repo.close()
        await delete_tenants(dsn, [tenant_id])
