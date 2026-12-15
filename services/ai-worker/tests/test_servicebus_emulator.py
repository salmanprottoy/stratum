from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager

import pytest
from azure.servicebus import ServiceBusMessage, ServiceBusReceivedMessage
from azure.servicebus.aio import ServiceBusClient

from stratum_worker.consumer import ServiceBusBroker, _message_body
from stratum_worker.events import DocumentUploaded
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
