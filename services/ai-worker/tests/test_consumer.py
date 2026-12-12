from __future__ import annotations

import json
import time

from stratum_worker.consumer import KafkaBroker
from tests.fakes import make_event


def event_body(event) -> bytes:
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


class FakeMessage:
    topic = "documents.uploaded.v1"
    partition = 0
    offset = 4
    key = b"document-key"

    def __init__(
        self, value: bytes, headers: list[tuple[str, bytes]] | None = None
    ) -> None:
        self.value = value
        self.headers = headers or []


class FakeConsumer:
    def __init__(self, message: FakeMessage) -> None:
        self.message: FakeMessage | None = message
        self.commits: list[dict] = []

    def __aiter__(self):
        return self

    async def __anext__(self) -> FakeMessage:
        if self.message is None:
            raise StopAsyncIteration
        message, self.message = self.message, None
        return message

    async def commit(self, offsets: dict) -> None:
        self.commits.append(offsets)


class FakeProducer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, bytes | None, dict[str, bytes]]] = []

    async def send_and_wait(
        self,
        topic: str,
        *,
        value: bytes,
        key: bytes | None,
        headers: list[tuple[str, bytes]],
    ) -> None:
        self.sent.append((topic, value, key, dict(headers)))


async def test_kafka_busy_reschedule_keeps_the_attempt_count() -> None:
    event = make_event(b"data")
    message = FakeMessage(event_body(event))
    consumer = FakeConsumer(message)
    producer = FakeProducer()
    broker = KafkaBroker(["localhost:9092"], "documents.uploaded.v1", "stratum")
    broker._consumer = consumer
    broker._producer = producer

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.reschedule(30)
    await stream.aclose()

    assert delivery.attempt == 1
    assert len(producer.sent) == 1
    topic, value, key, headers = producer.sent[0]
    assert topic == "documents.uploaded.v1.retry"
    assert value == message.value
    assert key == message.key
    assert headers["x-attempt"] == b"1"
    assert 0 < float(headers["x-not-before"]) - time.time() < 60
    assert len(consumer.commits) == 1


async def test_kafka_dead_letter_routes_to_dlq_topic_with_code_and_attempt() -> None:
    event = make_event(b"data")
    message = FakeMessage(event_body(event), headers=[("x-attempt", b"3")])
    consumer = FakeConsumer(message)
    producer = FakeProducer()
    broker = KafkaBroker(["localhost:9092"], "documents.uploaded.v1", "stratum")
    broker._consumer = consumer
    broker._producer = producer

    stream = broker.messages()
    delivery = await anext(stream)
    await delivery.dead_letter("blob_unavailable")
    await stream.aclose()

    assert len(producer.sent) == 1
    topic, value, key, headers = producer.sent[0]
    assert topic == "documents.uploaded.v1.dlq"
    assert value == message.value
    assert key == message.key
    assert headers["x-error-code"] == b"blob_unavailable"
    assert headers["x-attempt"] == b"3"
    assert len(consumer.commits) == 1


async def test_kafka_invalid_event_goes_straight_to_dlq_without_a_delivery() -> None:
    message = FakeMessage(b"not-json")
    consumer = FakeConsumer(message)
    producer = FakeProducer()
    broker = KafkaBroker(["localhost:9092"], "documents.uploaded.v1", "stratum")
    broker._consumer = consumer
    broker._producer = producer

    deliveries = [delivery async for delivery in broker.messages()]

    assert deliveries == []
    assert len(producer.sent) == 1
    topic, value, key, headers = producer.sent[0]
    assert topic == "documents.uploaded.v1.dlq"
    assert value == b"not-json"
    assert key == message.key
    assert headers["x-error-code"] == b"invalid_event"
    assert headers["x-attempt"] == b"1"
    assert len(consumer.commits) == 1


async def test_kafka_malformed_headers_fall_back_to_attempt_one() -> None:
    event = make_event(b"data")
    message = FakeMessage(
        event_body(event), headers=[("x-attempt", b"oops"), ("x-not-before", b"bad")]
    )
    consumer = FakeConsumer(message)
    broker = KafkaBroker(["localhost:9092"], "documents.uploaded.v1", "stratum")
    broker._consumer = consumer
    broker._producer = FakeProducer()

    stream = broker.messages()
    delivery = await anext(stream)
    await stream.aclose()

    assert delivery.attempt == 1
