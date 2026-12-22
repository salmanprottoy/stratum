from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager, suppress
from uuid import uuid4

import asyncpg
import pytest
from azure.servicebus import ServiceBusMessage, ServiceBusReceivedMessage, ServiceBusSubQueue
from azure.servicebus.aio import ServiceBusClient

from stratum_worker.consumer import ServiceBusBroker, _message_body
from stratum_worker.dlq import (
    ServiceBusDLQ,
    decode_servicebus_dead_letter,
    format_table,
    replay_all,
    replay_all_servicebus,
    replay_document_servicebus,
)
from stratum_worker.events import DocumentUploaded
from stratum_worker.repository import Repository
from tests.fakes import make_event

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_SERVICEBUS_CONNECTION_STRING"),
    reason="TEST_SERVICEBUS_CONNECTION_STRING is not set; run make test-servicebus",
)

QUEUE = os.getenv("TEST_SERVICEBUS_QUEUE", "documents")
EVENT_TYPE = "document.uploaded.v1"


def envelope_body(event: DocumentUploaded) -> bytes:
    return json.dumps(
        {
            "event_id": str(event.event_id),
            "event_type": EVENT_TYPE,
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


def normalized_properties(properties: dict | None) -> dict:
    """Decode emulator application properties that come back as bytes."""

    def text(value):
        return value.decode() if isinstance(value, bytes) else value

    return {text(key): text(value) for key, value in (properties or {}).items()}


def bus_message(event: DocumentUploaded) -> ServiceBusMessage:
    return ServiceBusMessage(
        envelope_body(event),
        message_id=str(event.event_id),
        correlation_id=event.correlation_id,
        content_type="application/json",
        subject=EVENT_TYPE,
        application_properties={
            "event_type": EVENT_TYPE,
            "tenant_id": str(event.tenant_id),
            "traceparent": event.traceparent,
            "correlation_id": event.correlation_id,
        },
    )


class RecordingReceiver:
    """Keep received SDK messages so the test can check wire metadata."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.messages = []

    async def receive_messages(self, max_message_count=1, max_wait_time=None):
        batch = await self.inner.receive_messages(
            max_message_count=max_message_count, max_wait_time=max_wait_time
        )
        self.messages.extend(batch)
        return batch

    async def complete_message(self, message) -> None:
        await self.inner.complete_message(message)

    async def abandon_message(self, message) -> None:
        await self.inner.abandon_message(message)

    async def dead_letter_message(self, message, reason=None) -> None:
        await self.inner.dead_letter_message(message, reason=reason)


@asynccontextmanager
async def open_broker():
    """Wire ServiceBusBroker to the emulator without its workload identity path.

    The emulator accepts only its static test connection string. Production
    build_broker and ServiceBusBroker.start still use DefaultAzureCredential.
    """
    connection_string = os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
    async with ServiceBusClient.from_connection_string(connection_string) as client:
        async with client.get_queue_receiver(
            queue_name=QUEUE, max_wait_time=5
        ) as raw_receiver:
            async with client.get_queue_sender(queue_name=QUEUE) as sender:
                recording = RecordingReceiver(raw_receiver)
                broker = ServiceBusBroker("localhost", QUEUE)
                broker._receiver = recording
                broker._sender = sender
                yield broker, recording, client


async def drain(receiver) -> None:
    while True:
        messages = await receiver.receive_messages(
            max_message_count=10, max_wait_time=1
        )
        if not messages:
            return
        for message in messages:
            await receiver.complete_message(message)


SCHEDULED_DELAY_SECONDS = 3.0


async def peek_queue() -> list[ServiceBusReceivedMessage]:
    """Open a fresh receiver and peek the queue after releasing old locks."""
    async with open_broker() as (_, recording, _client):
        return await recording.inner.peek_messages(
            max_message_count=10, timeout=5
        )


async def assert_queue_empty_after_lock_release() -> None:
    """Open a fresh receiver after the old lock is released and check the queue.

    An empty receive on the receiver that still holds a peek lock cannot prove
    that the message was completed: a locked message is hidden for the lock
    duration. Closing the receiver releases the lock, and peek includes locked
    and scheduled messages, so the original sequence would reappear if it was
    not completed.
    """
    assert await peek_queue() == []


async def test_consumer_receives_and_acks_emulator_message() -> None:
    event = make_event(b"hello")
    async with open_broker() as (broker, recording, client):
        await drain(recording)
        recording.messages.clear()
        async with client.get_queue_sender(queue_name=QUEUE) as sender:
            await sender.send_messages(bus_message(event))

        stream = broker.messages()
        try:
            delivery = await asyncio.wait_for(anext(stream), timeout=15)
        finally:
            await stream.aclose()

        assert delivery.event == event
        assert delivery.attempt == 1
        await delivery.ack()

    await assert_queue_empty_after_lock_release()


async def drain_main(client) -> None:
    async with client.get_queue_receiver(queue_name=QUEUE, max_wait_time=2) as receiver:
        while True:
            messages = await receiver.receive_messages(
                max_message_count=10, max_wait_time=1
            )
            if not messages:
                return
            for message in messages:
                await receiver.complete_message(message)


async def drain_dlq(client) -> None:
    async with client.get_queue_receiver(
        queue_name=QUEUE, sub_queue=ServiceBusSubQueue.DEAD_LETTER, max_wait_time=5
    ) as receiver:
        while True:
            messages = await receiver.receive_messages(
                max_message_count=10, max_wait_time=1
            )
            if not messages:
                return
            for message in messages:
                await receiver.complete_message(message)


async def send_to_dlq(client, entries: list[tuple[ServiceBusMessage, str]]) -> None:
    """Send messages to the main queue and dead-letter them with a reason."""
    async with client.get_queue_sender(queue_name=QUEUE) as sender:
        for message, _reason in entries:
            await sender.send_messages(message)
    reasons = {str(message.message_id): reason for message, reason in entries}
    received = []
    async with client.get_queue_receiver(queue_name=QUEUE, max_wait_time=5) as receiver:
        deadline = time.monotonic() + 20
        while len(received) < len(entries) and time.monotonic() < deadline:
            batch = await receiver.receive_messages(
                max_message_count=len(entries) - len(received), max_wait_time=2
            )
            received.extend(batch)
        assert len(received) == len(entries)
        for message in received:
            await receiver.dead_letter_message(
                message, reason=reasons[str(message.message_id)]
            )


async def wait_for_dlq_count(client, expected: int, timeout: float = 10.0) -> list:
    deadline = time.monotonic() + timeout
    last: list = []
    async with client.get_queue_receiver(
        queue_name=QUEUE, sub_queue=ServiceBusSubQueue.DEAD_LETTER, max_wait_time=5
    ) as receiver:
        while time.monotonic() < deadline:
            last = await receiver.peek_messages(max_message_count=10, timeout=2)
            if len(last) == expected:
                return last
            await asyncio.sleep(0.2)
    raise AssertionError(f"expected {expected} dead letters, found {len(last)}")


class MemoryReplayStore:
    def __init__(self, allowed: set | None = None) -> None:
        self.allowed = allowed
        self.calls: list = []

    async def requeue(
        self,
        document_id,
        tenant_id,
        correlation_id: str,
        trace_parent: str | None,
        payload: bytes,
    ) -> bool:
        self.calls.append(document_id)
        if self.allowed is None:
            return True
        return document_id in self.allowed


async def test_dlq_admin_lists_native_servicebus_dead_letters_with_cursor() -> None:
    event_one = make_event(b"one")
    event_two = make_event(b"two")
    async with ServiceBusClient.from_connection_string(
        os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
    ) as client:
        await drain_main(client)
        try:
            await drain_dlq(client)
            await send_to_dlq(
                client,
                [
                    (bus_message(event_one), "pdf_parse_failed"),
                    (bus_message(event_two), "blob_unavailable"),
                ],
            )
            await wait_for_dlq_count(client, 2)
            queue = ServiceBusDLQ("localhost", QUEUE, client=client)

            first = await queue.list_page(limit=1, timeout=5)
            assert len(first.items) == 1
            item = first.items[0]
            assert item.broker == "servicebus"
            assert item.event is not None
            assert item.event.document_id == event_one.document_id
            assert item.error_code == "pdf_parse_failed"
            assert item.attempt >= 1
            assert item.sequence_number is not None
            assert first.next_cursor is not None
            assert "SEQUENCE" in format_table(first.items)

            second = await queue.list_page(
                limit=1, after=first.next_cursor, timeout=5
            )
            assert len(second.items) == 1
            assert second.items[0].event is not None
            assert second.items[0].event.document_id == event_two.document_id
            assert second.items[0].error_code == "blob_unavailable"
            assert second.next_cursor is None

            # Peek does not lock or remove either dead letter.
            assert len(await wait_for_dlq_count(client, 2)) == 2
        finally:
            await drain_dlq(client)


async def test_dlq_replay_all_completes_only_replayed_servicebus_messages() -> None:
    replayed_event = make_event(b"replayed")
    skipped_event = make_event(b"skipped")
    async with ServiceBusClient.from_connection_string(
        os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
    ) as client:
        await drain_main(client)
        try:
            await drain_dlq(client)
            invalid = ServiceBusMessage(
                b"not json", message_id=f"invalid-{uuid4().hex}"
            )
            await send_to_dlq(
                client,
                [
                    (bus_message(replayed_event), "pdf_parse_failed"),
                    (invalid, "invalid_event"),
                    (bus_message(skipped_event), "blob_unavailable"),
                ],
            )
            await wait_for_dlq_count(client, 3)
            queue = ServiceBusDLQ("localhost", QUEUE, client=client)
            store = MemoryReplayStore({replayed_event.document_id})

            report = await replay_all_servicebus(
                queue, store, page_size=10, timeout=5
            )

            assert report.replayed == [replayed_event.document_id]
            assert report.skipped_not_failed == [skipped_event.document_id]
            assert report.skipped_invalid == 1
            assert report.failed == []
            assert report.scanned == 3
            remaining = await wait_for_dlq_count(client, 2)
            # The replayed message is removed; the invalid and skipped ones stay.
            kept = [decode_servicebus_dead_letter(item) for item in remaining]
            assert any(item.event is None for item in kept)
            assert any(
                item.event is not None
                and item.event.document_id == skipped_event.document_id
                for item in kept
            )
            assert not any(
                item.event is not None
                and item.event.document_id == replayed_event.document_id
                for item in kept
            )
        finally:
            await drain_dlq(client)


async def test_dlq_replay_document_removes_only_the_target_servicebus_message() -> None:
    other_event = make_event(b"other")
    target_event = make_event(b"target")
    async with ServiceBusClient.from_connection_string(
        os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
    ) as client:
        await drain_main(client)
        try:
            await drain_dlq(client)
            await send_to_dlq(
                client,
                [
                    (bus_message(other_event), "blob_unavailable"),
                    (bus_message(target_event), "pdf_parse_failed"),
                ],
            )
            await wait_for_dlq_count(client, 2)
            queue = ServiceBusDLQ("localhost", QUEUE, client=client)
            store = MemoryReplayStore({target_event.document_id})

            report, found = await replay_document_servicebus(
                queue, store, target_event.document_id, page_size=10, timeout=5
            )

            assert found is True
            assert report.replayed == [target_event.document_id]
            assert report.failed == []
            assert store.calls == [target_event.document_id]
            remaining = await wait_for_dlq_count(client, 1)
            kept = decode_servicebus_dead_letter(remaining[0])
            assert kept.event is not None
            assert kept.event.document_id == other_event.document_id
        finally:
            await drain_dlq(client)


async def test_dlq_replay_all_reports_incomplete_when_dead_letter_is_locked() -> None:
    locked_event = make_event(b"locked")
    free_event = make_event(b"free")
    async with ServiceBusClient.from_connection_string(
        os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
    ) as client:
        await drain_main(client)
        try:
            await drain_dlq(client)
            await send_to_dlq(
                client,
                [
                    (bus_message(locked_event), "blob_unavailable"),
                    (bus_message(free_event), "blob_unavailable"),
                ],
            )
            await wait_for_dlq_count(client, 2)
            blocker = client.get_queue_receiver(
                queue_name=QUEUE,
                sub_queue=ServiceBusSubQueue.DEAD_LETTER,
                max_wait_time=5,
            )
            async with blocker:
                first = await blocker.receive_messages(
                    max_message_count=1, max_wait_time=5
                )
                assert len(first) == 1
                try:
                    queue = ServiceBusDLQ("localhost", QUEUE, client=client)
                    report = await replay_all_servicebus(
                        queue, MemoryReplayStore(), page_size=10, timeout=2
                    )
                    assert report.incomplete is True
                    assert report.scanned == 1
                    assert report.replayed == [free_event.document_id]
                finally:
                    await blocker.abandon_message(first[0])
            remaining = await wait_for_dlq_count(client, 1)
            kept = decode_servicebus_dead_letter(remaining[0])
            assert kept.event is not None
            assert kept.event.document_id == locked_event.document_id
        finally:
            await drain_dlq(client)


async def test_dlq_replay_dry_run_peeks_without_removing_servicebus_messages() -> None:
    event = make_event(b"dry")
    async with ServiceBusClient.from_connection_string(
        os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
    ) as client:
        await drain_main(client)
        try:
            await drain_dlq(client)
            await send_to_dlq(client, [(bus_message(event), "blob_unavailable")])
            await wait_for_dlq_count(client, 1)
            queue = ServiceBusDLQ("localhost", QUEUE, client=client)

            report = await replay_all(queue, None, page_size=10, dry_run=True, timeout=5)

            assert report.would_replay == [event.document_id]
            assert report.replayed == []
            assert report.failed == []
            assert len(await wait_for_dlq_count(client, 1)) == 1
        finally:
            await drain_dlq(client)


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is not set; run make test-servicebus or test-integration",
)
async def test_dlq_replay_servicebus_requeues_failed_document_with_outbox() -> None:
    dsn = os.environ["TEST_DATABASE_URL"]
    event = make_event(b"invoice total forty two euros")
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            "INSERT INTO tenants (id, slug) VALUES ($1, $2)",
            event.tenant_id,
            f"sb-dlq-{event.tenant_id}",
        )
        await connection.execute(
            """
            INSERT INTO documents
                (id, tenant_id, idempotency_key, filename, content_type,
                 byte_size, content_sha256, blob_uri, status, error_code)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'FAILED', 'pdf_parse_failed')
            """,
            event.document_id,
            event.tenant_id,
            f"sb-dlq-{event.document_id}",
            event.filename,
            event.content_type,
            event.byte_size,
            event.content_sha256,
            event.blob_uri,
        )
    finally:
        await connection.close()

    repo = None
    try:
        async with ServiceBusClient.from_connection_string(
            os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
        ) as client:
            await drain_dlq(client)
            await send_to_dlq(client, [(bus_message(event), "pdf_parse_failed")])
            await wait_for_dlq_count(client, 1)
            repo = await Repository.connect(dsn)
            queue = ServiceBusDLQ("localhost", QUEUE, client=client)

            report = await replay_all_servicebus(
                queue, repo, page_size=10, timeout=5
            )

            assert report.replayed == [event.document_id]
            assert report.failed == []
            connection = await asyncpg.connect(dsn)
            try:
                row = await connection.fetchrow(
                    "SELECT status, error_code FROM documents WHERE id = $1",
                    event.document_id,
                )
                assert row["status"] == "PENDING"
                assert row["error_code"] is None
                outbox = await connection.fetch(
                    "SELECT payload, published_at FROM outbox_events "
                    "WHERE tenant_id = $1",
                    event.tenant_id,
                )
                assert len(outbox) == 1
                assert outbox[0]["published_at"] is None
                stored = outbox[0]["payload"]
                if isinstance(stored, str):
                    stored = json.loads(stored)
                assert stored["payload"]["document_id"] == str(event.document_id)
            finally:
                await connection.close()
            await wait_for_dlq_count(client, 0)
    finally:
        if repo is not None:
            await repo.close()
        cleanup = await asyncpg.connect(dsn)
        try:
            await cleanup.execute(
                "DELETE FROM outbox_events WHERE tenant_id = $1", event.tenant_id
            )
            await cleanup.execute(
                "DELETE FROM tenants WHERE id = $1", event.tenant_id
            )
        finally:
            await cleanup.close()
        async with ServiceBusClient.from_connection_string(
            os.environ["TEST_SERVICEBUS_CONNECTION_STRING"]
        ) as client:
            with suppress(Exception):
                await drain_dlq(client)


async def test_busy_retry_completes_original_and_schedules_fresh_copy() -> None:
    event = make_event(b"hello")
    sent_body = envelope_body(event)
    async with open_broker() as (broker, recording, client):
        await drain(recording)
        recording.messages.clear()
        async with client.get_queue_sender(queue_name=QUEUE) as sender:
            await sender.send_messages(bus_message(event))

        stream = broker.messages()
        try:
            original = await asyncio.wait_for(anext(stream), timeout=15)
            assert original.event == event
            assert original.attempt == 1
            original_sequence = recording.messages[-1].sequence_number

            rescheduled_at = time.monotonic()
            await original.reschedule(SCHEDULED_DELAY_SECONDS)
        finally:
            await stream.aclose()

    # The old receiver is closed, so a leaked original would reappear in the
    # queue. Peek must show only the new scheduled copy, never the original.
    async with open_broker() as (broker, recording, _client):
        peeked = await recording.inner.peek_messages(
            max_message_count=10, timeout=5
        )
        assert original_sequence not in {
            message.sequence_number for message in peeked
        }

        stream = broker.messages()
        try:
            copy = await asyncio.wait_for(anext(stream), timeout=15)
            received_at = time.monotonic()
            assert received_at >= rescheduled_at + SCHEDULED_DELAY_SECONDS
            assert copy.event == event
            assert copy.attempt == 1

            raw_copy = recording.messages[-1]
            # The emulator reports 0 for the first delivery of a scheduled
            # message; Service Bus reports 1. The broker normalizes both to
            # attempt 1, and anything above 1 means the copy reused a delivery.
            assert raw_copy.delivery_count in (None, 0, 1)
            assert copy.attempt == 1
            assert _message_body(raw_copy) == sent_body
            assert str(raw_copy.correlation_id) == event.correlation_id
            assert raw_copy.content_type == "application/json"
            assert raw_copy.subject == EVENT_TYPE
            assert normalized_properties(raw_copy.application_properties) == {
                "event_type": EVENT_TYPE,
                "tenant_id": str(event.tenant_id),
                "traceparent": event.traceparent,
                "correlation_id": event.correlation_id,
            }

            await copy.ack()
        finally:
            await stream.aclose()

    await assert_queue_empty_after_lock_release()
