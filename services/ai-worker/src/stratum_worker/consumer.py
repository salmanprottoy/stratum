from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from azure.identity import DefaultAzureCredential
from azure.servicebus import ServiceBusClient

from .config import Settings
from .events import DocumentUploaded, InvalidEvent, parse_document_uploaded
from .pipeline import Pipeline
from .repository import Repository
from .telemetry import WorkerMetrics

logger = logging.getLogger(__name__)


@dataclass
class Delivery:
    """One broker message plus the ways to settle it.

    ack: remove the message.
    retry: schedule the same event again with an incremented attempt count.
    dead_letter: park the message for an operator.
    """

    event: DocumentUploaded
    attempt: int
    ack: Callable[[], Awaitable[None]]
    retry: Callable[[int, float], Awaitable[None]]
    dead_letter: Callable[[str], Awaitable[None]]


class WorkerLoop:
    def __init__(
        self,
        pipeline: Pipeline,
        repo: Repository,
        max_attempts: int = 3,
        retry_base_seconds: float = 1.0,
        metrics: WorkerMetrics | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.repo = repo
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.metrics = metrics

    async def handle(self, delivery: Delivery) -> None:
        started = time.monotonic()
        outcome = await self.pipeline.handle(delivery.event)
        if self.metrics:
            self.metrics.observe_processing(time.monotonic() - started)

        code = outcome.error_code or "unknown"

        if outcome.action == "ack":
            await delivery.ack()
            return

        if outcome.action == "retry":
            if code == "document_busy":
                # Another worker holds a live lease. Failing the document here
                # would corrupt state while that worker is still indexing it.
                # Retry with a long delay and never count it as poison.
                delay = max(30.0, self.retry_base_seconds * (2 ** (delivery.attempt - 1)))
                await delivery.retry(delivery.attempt + 1, delay)
                return
            if delivery.attempt >= self.max_attempts:
                await self.repo.fail(
                    delivery.event.document_id, delivery.event.tenant_id, code
                )
                if self.metrics:
                    self.metrics.failed(code)
                    self.metrics.dlq(code)
                logger.error(
                    "message dead-lettered after max attempts",
                    extra={"code": code, "attempt": delivery.attempt},
                )
                await delivery.dead_letter(code)
                return
            delay = self.retry_base_seconds * (2 ** (delivery.attempt - 1))
            await delivery.retry(delivery.attempt + 1, delay)
            return

        if self.metrics:
            self.metrics.dlq(code)
        await delivery.dead_letter(code)


class KafkaBroker:
    """Kafka and Redpanda adapter.

    Kafka has no native dead-letter queue, so the worker owns two extra topics:
    <topic>.retry with a not-before header, and <topic>.dlq.
    """

    def __init__(self, brokers: list[str], topic: str, group: str) -> None:
        self.brokers = brokers
        self.topic = topic
        self.group = group
        self.retry_topic = f"{topic}.retry"
        self.dlq_topic = f"{topic}.dlq"
        self._producer: AIOKafkaProducer | None = None
        self._consumer: AIOKafkaConsumer | None = None

    async def start(self) -> None:
        self._producer = AIOKafkaProducer(
            bootstrap_servers=self.brokers,
            acks="all",
            enable_idempotence=True,
            # Keep the retry and DLQ path on the same codec as the Go
            # publisher: gzip needs no native library on either side.
            compression_type="gzip",
        )
        await self._producer.start()
        self._consumer = AIOKafkaConsumer(
            self.topic,
            self.retry_topic,
            bootstrap_servers=self.brokers,
            group_id=self.group,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
        )
        await self._consumer.start()

    async def stop(self) -> None:
        if self._consumer is not None:
            await self._consumer.stop()
        if self._producer is not None:
            await self._producer.stop()

    async def messages(self) -> AsyncIterator[Delivery]:
        if self._consumer is None or self._producer is None:
            raise RuntimeError("broker is not started")
        async for message in self._consumer:
            attempt = _header_int(message.headers, "x-attempt", 1)
            not_before = _header_float(message.headers, "x-not-before", 0.0)
            if not_before > time.time():
                await asyncio.sleep(min(not_before - time.time(), 30.0))
            try:
                event = parse_document_uploaded(message.value)
            except InvalidEvent as exc:
                logger.warning("invalid event moved to dlq", extra={"error": str(exc)})
                await self._to_dlq(message.value, message.key, "invalid_event", attempt)
                await self._commit(message)
                continue

            yield Delivery(
                event=event,
                attempt=attempt,
                ack=lambda m=message: self._commit(m),
                retry=lambda next_attempt, delay, m=message: self._retry(
                    m, next_attempt, delay
                ),
                dead_letter=lambda code, m=message: self._dead_letter(m, code),
            )

    async def _commit(self, message) -> None:
        assert self._consumer is not None
        await self._consumer.commit(
            {TopicPartition(message.topic, message.partition): message.offset + 1}
        )

    async def _retry(self, message, next_attempt: int, delay: float) -> None:
        assert self._producer is not None
        await self._producer.send_and_wait(
            self.retry_topic,
            value=message.value,
            key=message.key,
            headers=[
                ("x-attempt", str(next_attempt).encode()),
                ("x-not-before", str(time.time() + delay).encode()),
            ],
        )
        await self._commit(message)

    async def _dead_letter(self, message, code: str) -> None:
        attempt = _header_int(message.headers, "x-attempt", 1)
        await self._to_dlq(message.value, message.key, code, attempt)
        await self._commit(message)

    async def _to_dlq(self, value: bytes, key: bytes | None, code: str, attempt: int) -> None:
        assert self._producer is not None
        await self._producer.send_and_wait(
            self.dlq_topic,
            value=value,
            key=key,
            headers=[
                ("x-error-code", code.encode()),
                ("x-attempt", str(attempt).encode()),
            ],
        )


class ServiceBusBroker:
    """Azure Service Bus adapter with native abandon and dead-letter."""

    def __init__(self, fully_qualified_namespace: str, queue: str) -> None:
        self.fqdn = fully_qualified_namespace
        self.queue = queue
        self._credential: DefaultAzureCredential | None = None
        self._client: ServiceBusClient | None = None
        self._receiver = None

    async def start(self) -> None:
        self._credential = DefaultAzureCredential()
        self._client = ServiceBusClient(self.fqdn, self._credential)
        self._receiver = self._client.get_queue_receiver(
            queue_name=self.queue, max_wait_time=5
        )
        await self._receiver.__aenter__()

    async def stop(self) -> None:
        if self._receiver is not None:
            await self._receiver.__aexit__(None, None, None)
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()

    async def messages(self) -> AsyncIterator[Delivery]:
        if self._receiver is None:
            raise RuntimeError("broker is not started")
        while True:
            batch = await self._receiver.receive_messages(
                max_message_count=10, max_wait_time=5
            )
            for message in batch:
                attempt = max(1, int(message.delivery_count or 1))
                body = message.body if isinstance(message.body, bytes) else bytes(message.body)
                try:
                    event = parse_document_uploaded(body)
                except InvalidEvent as exc:
                    logger.warning("invalid event dead-lettered", extra={"error": str(exc)})
                    await self._receiver.dead_letter_message(message, reason="invalid_event")
                    continue
                yield Delivery(
                    event=event,
                    attempt=attempt,
                    ack=lambda m=message: self._receiver.complete_message(m),
                    retry=lambda _next, _delay, m=message: self._receiver.abandon_message(m),
                    dead_letter=lambda code, m=message: self._receiver.dead_letter_message(
                        m, reason=code
                    ),
                )


def build_broker(settings: Settings) -> KafkaBroker | ServiceBusBroker:
    if settings.broker_backend == "kafka":
        return KafkaBroker(settings.kafka_brokers, settings.kafka_topic, settings.kafka_group)
    return ServiceBusBroker(settings.servicebus_fqdn, settings.servicebus_queue)


async def run(broker, worker: WorkerLoop) -> None:
    await broker.start()
    try:
        async for delivery in broker.messages():
            try:
                await worker.handle(delivery)
            except Exception:
                logger.exception("failed to settle message")
    finally:
        await broker.stop()


def _headers(raw) -> dict[str, bytes]:
    return {key: value for key, value in (raw or [])}


def _header_int(raw, name: str, default: int) -> int:
    value = _headers(raw).get(name)
    if not value:
        return default
    try:
        return max(1, int(value.decode()))
    except (ValueError, UnicodeDecodeError):
        return default


def _header_float(raw, name: str, default: float) -> float:
    value = _headers(raw).get(name)
    if not value:
        return default
    try:
        return float(value.decode())
    except (ValueError, UnicodeDecodeError):
        return default
