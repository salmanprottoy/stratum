from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import asyncpg
import pytest
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic

from stratum_worker.consumer import KafkaBroker, WorkerLoop
from stratum_worker.errors import TransientError
from stratum_worker.events import DocumentUploaded, parse_document_uploaded
from stratum_worker.extract import TextExtractor
from stratum_worker.pipeline import Pipeline
from stratum_worker.providers import FakeEmbedder, FakeMetadataExtractor
from stratum_worker.repository import Repository
from tests.fakes import make_event

pytestmark = pytest.mark.skipif(
    not (os.getenv("TEST_DATABASE_URL") and os.getenv("TEST_KAFKA_BROKERS")),
    reason="TEST_DATABASE_URL and TEST_KAFKA_BROKERS are required",
)


@pytest.fixture
async def topic() -> AsyncIterator[str]:
    name = f"documents.uploaded.e2e.{uuid4().hex[:8]}"
    brokers = [part.strip() for part in os.environ["TEST_KAFKA_BROKERS"].split(",") if part.strip()]
    admin = AIOKafkaAdminClient(bootstrap_servers=brokers)
    await admin.start()
    try:
        await admin.create_topics(
            [
                NewTopic(name, num_partitions=1, replication_factor=1),
                NewTopic(f"{name}.retry", num_partitions=1, replication_factor=1),
                NewTopic(f"{name}.dlq", num_partitions=1, replication_factor=1),
            ]
        )
        yield name
    finally:
        with contextlib.suppress(Exception):
            await admin.delete_topics([name, f"{name}.retry", f"{name}.dlq"])
        await admin.close()


class FlakyBlobs:
    """Fails the first fetch, then returns the bytes. This is the fault."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls = 0

    async def get(self, uri: str) -> bytes:
        self.calls += 1
        if self.calls == 1:
            raise TransientError("blob_unavailable")
        return self.data


class AlwaysFailBlobs:
    """Raises a retryable error on every fetch."""

    def __init__(self) -> None:
        self.calls = 0

    async def get(self, uri: str) -> bytes:
        self.calls += 1
        raise TransientError("blob_unavailable")


class StaticBlobs:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls = 0

    async def get(self, uri: str) -> bytes:
        self.calls += 1
        return self.data


def encode(event: DocumentUploaded) -> bytes:
    return json.dumps(
        {
            "event_id": str(event.event_id),
            "event_type": "document.uploaded.v1",
            "schema_version": "1.0",
            "tenant_id": str(event.tenant_id),
            "correlation_id": event.correlation_id,
            "traceparent": event.traceparent,
            "occurred_at": "2026-12-09T14:00:00Z",
            "payload": {
                "document_id": str(event.document_id),
                "blob_uri": event.blob_uri,
                "filename": event.filename,
                "content_type": event.content_type,
                "byte_size": event.byte_size,
                "content_sha256": event.content_sha256,
            },
        }
    ).encode()


async def seed(dsn: str, event: DocumentUploaded) -> None:
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            "INSERT INTO tenants (id, slug) VALUES ($1, $2)",
            event.tenant_id,
            f"e2e-{event.tenant_id}",
        )
        await connection.execute(
            """
            INSERT INTO documents
                (id, tenant_id, idempotency_key, filename, content_type,
                 byte_size, content_sha256, blob_uri, status)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'PENDING')
            """,
            event.document_id,
            event.tenant_id,
            f"e2e-{event.document_id}",
            event.filename,
            event.content_type,
            event.byte_size,
            event.content_sha256,
            event.blob_uri,
        )
    finally:
        await connection.close()


async def wait_for_indexed(connection, document_id: UUID, timeout: float = 45.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        row = await connection.fetchrow(
            "SELECT status, error_code FROM documents WHERE id = $1", document_id
        )
        if row is None:
            raise AssertionError("document row disappeared")
        if row["status"] == "INDEXED":
            assert row["error_code"] is None
            return
        if row["status"] == "FAILED":
            raise AssertionError(f"document failed: {row['error_code']}")
        await asyncio.sleep(0.2)
    raise TimeoutError("document did not reach INDEXED")


async def wait_for_failed(connection, document_id: UUID, timeout: float = 20.0) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        row = await connection.fetchrow(
            "SELECT status, error_code FROM documents WHERE id = $1", document_id
        )
        if row is None:
            raise AssertionError("document row disappeared")
        if row["status"] == "FAILED":
            assert row["error_code"] is not None
            return row["error_code"]
        if row["status"] == "INDEXED":
            raise AssertionError("document indexed unexpectedly")
        await asyncio.sleep(0.1)
    raise TimeoutError("document did not reach FAILED")


async def read_many(topic: str, count: int, timeout: float = 10.0):
    brokers = [part.strip() for part in os.environ["TEST_KAFKA_BROKERS"].split(",") if part.strip()]
    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=brokers,
        group_id=f"e2e-read-{uuid4().hex}",
        auto_offset_reset="earliest",
        enable_auto_commit=False,
    )
    await consumer.start()
    try:
        messages = []
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while len(messages) < count:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"expected {count} messages on {topic}")
            messages.append(await asyncio.wait_for(consumer.getone(), remaining))
        return messages
    finally:
        await consumer.stop()


async def test_transient_blob_failure_retries_to_indexed(topic: str) -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    brokers = [part.strip() for part in os.environ["TEST_KAFKA_BROKERS"].split(",") if part.strip()]
    data = b"The invoice total for Acme is forty two euros."
    event = make_event(data)
    await seed(dsn, event)

    repo: Repository | None = None
    broker: KafkaBroker | None = None
    producer: AIOKafkaProducer | None = None
    checker: AIOKafkaConsumer | None = None
    consumer_task: asyncio.Task[None] | None = None
    db = None
    try:
        # The pipeline releases the claim on a retryable error, so the retry
        # can claim the row with the production 600-second lease.
        repo = await Repository.connect(dsn)
        blobs = FlakyBlobs(data)
        pipeline = Pipeline(
            repo=repo,
            blobs=blobs,
            extractor=TextExtractor(max_bytes=32 << 20),
            embedder=FakeEmbedder(dim=1536),
            metadata=FakeMetadataExtractor(),
            chunk_size=1000,
            chunk_overlap=100,
            max_bytes=32 << 20,
        )
        worker = WorkerLoop(
            pipeline=pipeline,
            repo=repo,
            max_attempts=3,
            retry_base_seconds=2.0,
        )
        broker = KafkaBroker(brokers, topic, f"e2e-worker-{uuid4().hex}")
        await broker.start()

        async def consume() -> None:
            async for delivery in broker.messages():
                await worker.handle(delivery)

        consumer_task = asyncio.create_task(consume())

        # Read the retry topic with a second group. The unique topic has one
        # message: the retry that the worker publishes after the blob failure.
        checker = AIOKafkaConsumer(
            f"{topic}.retry",
            bootstrap_servers=brokers,
            group_id=f"e2e-check-{uuid4().hex}",
            auto_offset_reset="earliest",
            enable_auto_commit=False,
        )
        await checker.start()

        producer = AIOKafkaProducer(
            bootstrap_servers=brokers,
            acks="all",
            compression_type="gzip",
        )
        await producer.start()
        started = time.time()
        await producer.send_and_wait(
            topic,
            value=encode(event),
            key=str(event.document_id).encode(),
        )

        db = await asyncpg.connect(dsn)
        await wait_for_indexed(db, event.document_id)
        assert blobs.calls == 2

        retry_message = await asyncio.wait_for(checker.getone(), timeout=10)
        headers = dict(retry_message.headers)
        assert headers["x-attempt"] == b"2"
        assert float(headers["x-not-before"]) > started
        retried = parse_document_uploaded(retry_message.value)
        assert retried.document_id == event.document_id

        # A document_busy detour would publish a second retry after 30s.
        # Exactly one retry message proves attempt 2 did the work.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(checker.getone(), timeout=1.0)

        chunk_count = await db.fetchval(
            "SELECT count(*) FROM document_chunks WHERE document_id = $1",
            event.document_id,
        )
        content = await db.fetchval(
            "SELECT content FROM document_chunks WHERE document_id = $1 ORDER BY chunk_index LIMIT 1",
            event.document_id,
        )
        assert chunk_count >= 1
        assert "invoice" in content.lower()

        # The same event again must not duplicate the chunk set. The claim
        # sees INDEXED and acknowledges without touching the chunks.
        await producer.send_and_wait(
            topic,
            value=encode(event),
            key=str(event.document_id).encode(),
        )
        await asyncio.sleep(1.0)
        assert await db.fetchval(
            "SELECT count(*) FROM document_chunks WHERE document_id = $1",
            event.document_id,
        ) == chunk_count
    finally:
        if consumer_task is not None:
            consumer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await consumer_task
        if checker is not None:
            await checker.stop()
        if producer is not None:
            await producer.stop()
        if broker is not None:
            await broker.stop()
        if repo is not None:
            await repo.close()
        if db is not None:
            await db.close()
        cleanup = await asyncpg.connect(dsn)
        try:
            await cleanup.execute("DELETE FROM tenants WHERE id = $1", event.tenant_id)
        finally:
            await cleanup.close()


async def test_malformed_pdf_fails_without_retry_and_goes_to_dlq(topic: str) -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    brokers = [part.strip() for part in os.environ["TEST_KAFKA_BROKERS"].split(",") if part.strip()]
    data = b"%PDF-1.4 not really"
    event = make_event(data, content_type="application/pdf", filename="bad.pdf")
    await seed(dsn, event)

    repo: Repository | None = None
    broker: KafkaBroker | None = None
    producer: AIOKafkaProducer | None = None
    consumer_task: asyncio.Task[None] | None = None
    db = None
    try:
        repo = await Repository.connect(dsn)
        blobs = StaticBlobs(data)
        pipeline = Pipeline(
            repo=repo,
            blobs=blobs,
            extractor=TextExtractor(max_bytes=32 << 20),
            embedder=FakeEmbedder(dim=1536),
            metadata=FakeMetadataExtractor(),
            chunk_size=1000,
            chunk_overlap=100,
            max_bytes=32 << 20,
        )
        worker = WorkerLoop(
            pipeline=pipeline,
            repo=repo,
            max_attempts=3,
            retry_base_seconds=0.1,
        )
        broker = KafkaBroker(brokers, topic, f"e2e-worker-{uuid4().hex}")
        await broker.start()

        async def consume() -> None:
            async for delivery in broker.messages():
                await worker.handle(delivery)

        consumer_task = asyncio.create_task(consume())
        producer = AIOKafkaProducer(bootstrap_servers=brokers, acks="all", compression_type="gzip")
        await producer.start()
        db = await asyncpg.connect(dsn)
        await producer.send_and_wait(
            topic,
            value=encode(event),
            key=str(event.document_id).encode(),
        )

        assert await wait_for_failed(db, event.document_id) == "pdf_parse_failed"
        assert blobs.calls == 1

        # A permanent error must not create a retry message.
        with pytest.raises(asyncio.TimeoutError):
            await read_many(f"{topic}.retry", 1, timeout=1.0)

        dlq = await read_many(f"{topic}.dlq", 1)
        headers = dict(dlq[0].headers)
        assert headers["x-error-code"] == b"pdf_parse_failed"
        assert headers["x-attempt"] == b"1"
        assert parse_document_uploaded(dlq[0].value).document_id == event.document_id
    finally:
        if consumer_task is not None:
            consumer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await consumer_task
        if producer is not None:
            await producer.stop()
        if broker is not None:
            await broker.stop()
        if repo is not None:
            await repo.close()
        if db is not None:
            await db.close()
        cleanup = await asyncpg.connect(dsn)
        try:
            await cleanup.execute("DELETE FROM tenants WHERE id = $1", event.tenant_id)
        finally:
            await cleanup.close()


async def test_transient_failure_exhausts_retries_and_goes_to_dlq(topic: str) -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    brokers = [part.strip() for part in os.environ["TEST_KAFKA_BROKERS"].split(",") if part.strip()]
    data = b"The invoice total for Acme is forty two euros."
    event = make_event(data)
    await seed(dsn, event)

    repo: Repository | None = None
    broker: KafkaBroker | None = None
    producer: AIOKafkaProducer | None = None
    consumer_task: asyncio.Task[None] | None = None
    db = None
    try:
        repo = await Repository.connect(dsn)
        blobs = AlwaysFailBlobs()
        pipeline = Pipeline(
            repo=repo,
            blobs=blobs,
            extractor=TextExtractor(max_bytes=32 << 20),
            embedder=FakeEmbedder(dim=1536),
            metadata=FakeMetadataExtractor(),
            chunk_size=1000,
            chunk_overlap=100,
            max_bytes=32 << 20,
        )
        worker = WorkerLoop(
            pipeline=pipeline,
            repo=repo,
            max_attempts=3,
            retry_base_seconds=0.1,
        )
        broker = KafkaBroker(brokers, topic, f"e2e-worker-{uuid4().hex}")
        await broker.start()

        async def consume() -> None:
            async for delivery in broker.messages():
                await worker.handle(delivery)

        consumer_task = asyncio.create_task(consume())
        producer = AIOKafkaProducer(bootstrap_servers=brokers, acks="all", compression_type="gzip")
        await producer.start()
        db = await asyncpg.connect(dsn)
        await producer.send_and_wait(
            topic,
            value=encode(event),
            key=str(event.document_id).encode(),
        )

        assert await wait_for_failed(db, event.document_id) == "blob_unavailable"
        assert blobs.calls == 3

        retries = await read_many(f"{topic}.retry", 2)
        assert [dict(message.headers)["x-attempt"] for message in retries] == [b"2", b"3"]
        assert all(
            parse_document_uploaded(message.value).document_id == event.document_id
            for message in retries
        )

        dlq = await read_many(f"{topic}.dlq", 1)
        headers = dict(dlq[0].headers)
        assert headers["x-error-code"] == b"blob_unavailable"
        assert headers["x-attempt"] == b"3"
    finally:
        if consumer_task is not None:
            consumer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await consumer_task
        if producer is not None:
            await producer.stop()
        if broker is not None:
            await broker.stop()
        if repo is not None:
            await repo.close()
        if db is not None:
            await db.close()
        cleanup = await asyncpg.connect(dsn)
        try:
            await cleanup.execute("DELETE FROM tenants WHERE id = $1", event.tenant_id)
        finally:
            await cleanup.close()
