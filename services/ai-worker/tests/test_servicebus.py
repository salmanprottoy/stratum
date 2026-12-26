from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from stratum_worker.consumer import ServiceBusBroker, _message_body
from tests.fakes import make_event


def event_body() -> bytes:
    event = make_event(b"data")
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


class EndOfBatches(Exception):
    pass


class FakeSender:
    def __init__(self, events: list[tuple]) -> None:
        self.events = events
        self.scheduled: list[tuple[object, datetime]] = []

    async def schedule_messages(self, message, schedule_time_utc):
        self.events.append(("schedule", message))
        self.scheduled.append((message, schedule_time_utc))
        return [1]


class FakeReceiver:
    def __init__(self, events: list[tuple]) -> None:
        self.events = events
        self.batches: list[list[object]] = []
        self.received: list[tuple[int, int]] = []
        self.completed: list[object] = []
        self.abandoned: list[object] = []
        self.dead: list[tuple[object, str]] = []
        self.deferred: list[object] = []

    async def receive_messages(self, max_message_count: int, max_wait_time: int):
        self.received.append((max_message_count, max_wait_time))
        if not self.batches:
            raise EndOfBatches
        return self.batches.pop(0)

    async def complete_message(self, message) -> None:
        self.events.append(("complete", message))
        self.completed.append(message)

    async def abandon_message(self, message) -> None:
        self.events.append(("abandon", message))
        self.abandoned.append(message)

    async def dead_letter_message(self, message, reason: str) -> None:
        self.events.append(("dead_letter", message))
        self.dead.append((message, reason))

    async def defer_message(self, message) -> None:
        self.events.append(("defer", message))
        self.deferred.append(message)


class FakeMessage:
    def __init__(self, body: bytes | None = None) -> None:
        self.body = body if body is not None else event_body()
        self.delivery_count = 3
        self.correlation_id = "corr-1"
        self.content_type = "application/json"
        self.subject = "document.uploaded.v1"
        self.application_properties = {"traceparent": "00-abc"}
        self.time_to_live = timedelta(days=30)


def sent_body(message) -> bytes:
    return _message_body(message)


def broker_with_fakes():
    broker = ServiceBusBroker("example.servicebus.windows.net", "documents")
    events: list[tuple] = []
    sender = FakeSender(events)
    receiver = FakeReceiver(events)
    broker._sender = sender
    broker._receiver = receiver
    return broker, sender, receiver, events


async def test_busy_retry_schedules_a_copy_then_completes_the_original() -> None:
    broker, sender, receiver, events = broker_with_fakes()
    message = FakeMessage()
    before = datetime.now(timezone.utc)

    await broker._reschedule(message, 30)

    assert len(sender.scheduled) == 1
    clone, when = sender.scheduled[0]
    assert clone is not message
    assert sent_body(clone) == message.body
    assert clone.correlation_id == "corr-1"
    assert clone.content_type == "application/json"
    assert clone.subject == "document.uploaded.v1"
    assert clone.application_properties == {"traceparent": "00-abc"}
    assert clone.time_to_live == timedelta(days=30)
    assert when >= before + timedelta(seconds=29)
    assert [event[0] for event in events] == ["schedule", "complete"]
    assert receiver.completed == [message]
    assert receiver.abandoned == []
    assert receiver.dead == []
    assert receiver.deferred == []


async def test_messages_wires_busy_reschedule_to_the_scheduled_copy() -> None:
    broker, sender, receiver, events = broker_with_fakes()
    message = FakeMessage()
    receiver.batches = [[message]]

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.reschedule(30)
    await stream.aclose()

    assert delivery.event.document_id is not None
    assert delivery.attempt == 3
    assert receiver.received == [(1, 5)]
    assert [event[0] for event in events] == ["schedule", "complete"]
    assert len(sender.scheduled) == 1
    assert receiver.completed == [message]
    assert receiver.abandoned == []
    assert receiver.dead == []


def test_message_body_joins_iterable_chunks() -> None:
    message = FakeMessage()
    message.body = (part for part in [b'{"hello":', b' "world"}'])

    assert _message_body(message) == b'{"hello": "world"}'


async def test_messages_ack_completes_the_message() -> None:
    broker, _, receiver, _ = broker_with_fakes()
    message = FakeMessage()
    receiver.batches = [[message]]

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.ack()
    await stream.aclose()

    assert receiver.completed == [message]
    assert receiver.abandoned == []
    assert receiver.dead == []


async def test_messages_retry_abandons_the_message() -> None:
    broker, _, receiver, _ = broker_with_fakes()
    message = FakeMessage()
    receiver.batches = [[message]]

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.retry(2, 1.0)
    await stream.aclose()

    assert receiver.abandoned == [message]
    assert receiver.completed == []
    assert receiver.dead == []


async def test_messages_dead_letter_uses_the_code() -> None:
    broker, _, receiver, _ = broker_with_fakes()
    message = FakeMessage()
    receiver.batches = [[message]]

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.dead_letter("unsupported_content_type")
    await stream.aclose()

    assert receiver.dead == [(message, "unsupported_content_type")]
    assert receiver.completed == []
    assert receiver.abandoned == []


async def test_messages_dead_letters_an_invalid_body() -> None:
    broker, _, receiver, _ = broker_with_fakes()
    message = FakeMessage(body=b"not json")
    receiver.batches = [[message]]

    stream = broker.messages()
    with pytest.raises(EndOfBatches):
        await anext(stream)

    assert receiver.dead == [(message, "invalid_event")]
    assert receiver.completed == []
    assert receiver.abandoned == []


class FakeRenewer:
    def __init__(self) -> None:
        self.registered: list[tuple[object, object, float | None]] = []
        self.closed = False

    def register(
        self,
        receiver,
        renewable,
        max_lock_renewal_duration: float | None = None,
    ) -> None:
        self.registered.append((receiver, renewable, max_lock_renewal_duration))

    async def close(self) -> None:
        self.closed = True


async def test_messages_registers_auto_lock_renewer_for_each_delivery() -> None:
    broker, _, receiver, _ = broker_with_fakes()
    renewer = FakeRenewer()
    broker._renewer = renewer
    message = FakeMessage()
    receiver.batches = [[message]]

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.ack()
    await stream.aclose()

    assert len(renewer.registered) == 1
    got_receiver, got_message, max_duration = renewer.registered[0]
    assert got_receiver is receiver
    assert got_message is message
    assert max_duration is not None and max_duration >= 600


async def test_messages_retry_honors_delay_before_abandoning(monkeypatch) -> None:
    import stratum_worker.consumer as consumer

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(consumer.asyncio, "sleep", fake_sleep)
    broker, _, receiver, events = broker_with_fakes()
    message = FakeMessage()
    receiver.batches = [[message]]

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.retry(2, 2.5)
    await stream.aclose()

    assert sleeps == [2.5]
    assert receiver.abandoned == [message]
    assert [event[0] for event in events] == ["abandon"]


async def test_stop_closes_auto_lock_renewer() -> None:
    broker = ServiceBusBroker("example.servicebus.windows.net", "documents")
    renewer = FakeRenewer()
    broker._renewer = renewer

    await broker.stop()

    assert renewer.closed is True
    assert broker._renewer is None
