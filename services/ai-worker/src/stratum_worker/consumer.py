from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from azure.identity.aio import DefaultAzureCredential
from azure.servicebus import ServiceBusMessage
from azure.servicebus.aio import AutoLockRenewer, ServiceBusClient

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
    retry: schedule a transient failure with an incremented attempt count.
    reschedule: delay a busy document without using a delivery attempt.
    dead_letter: park the message for an operator.
    """

    event: DocumentUploaded
    attempt: int
    ack: Callable[[], Awaitable[None]]
    retry: Callable[[int, float], Awaitable[None]]
    reschedule: Callable[[float], Awaitable[None]]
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
        final_attempt = delivery.attempt >= self.max_attempts
        outcome = await self.pipeline.handle(
            delivery.event, final_attempt=final_attempt
        )
        if self.metrics:
            self.metrics.observe_processing(time.monotonic() - started)

        code = outcome.error_code or "unknown"

        if outcome.action == "ack":
            await delivery.ack()
            return

        if outcome.action == "retry":
            if code == "document_busy":
                # Another worker holds a live lease. Never abandon this message
                # on Service Bus: every abandon uses a delivery and can dead-letter
                # a document that is still indexing. Reschedule a fresh copy.
                delay = max(30.0, self.retry_base_seconds * (2 ** (delivery.attempt - 1)))
                await delivery.reschedule(delay)
                return
            if final_attempt:
                if outcome.claim_token is None:
                    logger.warning(
                        "retry exhausted without claim token; skipping unfenced fail",
                        extra={"code": code, "attempt": delivery.attempt},
                    )
                    await delivery.ack()
                    return
                failed = await self.repo.fail(
                    delivery.event.document_id,
                    delivery.event.tenant_id,
                    code,
                    outcome.claim_token,
                )
                if not failed:
                    logger.warning(
                        "claim lost before final failure; ignoring stale write",
                        extra={"code": code, "attempt": delivery.attempt},
                    )
                    await delivery.ack()
                    return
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
                # A busy lease is not a failed delivery. Keep the same
                # attempt count when the retry topic carries the event.
                reschedule=lambda delay, m=message, a=attempt: self._retry(
                    m, a, delay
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
    """Azure Service Bus adapter with native abandon, scheduling and dead-letter."""

    def __init__(
        self,
        fully_qualified_namespace: str,
        queue: str,
        *,
        max_lock_renewal_duration: float = 600.0,
    ) -> None:
        self.fqdn = fully_qualified_namespace
        self.queue = queue
        self.max_lock_renewal_duration = max_lock_renewal_duration
        self._credential: DefaultAzureCredential | None = None
        self._client: ServiceBusClient | None = None
        self._receiver = None
        self._sender = None
        self._renewer: AutoLockRenewer | None = None

    async def start(self) -> None:
        self._credential = DefaultAzureCredential()
        self._client = ServiceBusClient(self.fqdn, self._credential)
        self._renewer = AutoLockRenewer(
            max_lock_renewal_duration=self.max_lock_renewal_duration
        )
        receiver = self._client.get_queue_receiver(
            queue_name=self.queue, max_wait_time=5
        )
        sender = self._client.get_queue_sender(queue_name=self.queue)
        await receiver.__aenter__()
        self._receiver = receiver
        await sender.__aenter__()
        self._sender = sender

    async def stop(self) -> None:
        if self._renewer is not None:
            await self._renewer.close()
            self._renewer = None
        if self._sender is not None:
            await self._sender.__aexit__(None, None, None)
            self._sender = None
        if self._receiver is not None:
            await self._receiver.__aexit__(None, None, None)
            self._receiver = None
        if self._client is not None:
            await self._client.close()
            self._client = None
        if self._credential is not None:
            await self._credential.close()
            self._credential = None

    async def messages(self) -> AsyncIterator[Delivery]:
        if self._receiver is None:
            raise RuntimeError("broker is not started")
        while True:
            # Process one message at a time. Prefetched messages would wait
            # behind the current pipeline and can lose their peek lock.
            batch = await self._receiver.receive_messages(
                max_message_count=1, max_wait_time=5
            )
            for message in batch:
                if self._renewer is not None:
                    self._renewer.register(
                        self._receiver,
                        message,
                        max_lock_renewal_duration=self.max_lock_renewal_duration,
                    )
                attempt = max(1, int(message.delivery_count or 1))
                body = _message_body(message)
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
                    retry=lambda _next, delay, m=message: self._retry(m, delay),
                    reschedule=lambda delay, m=message: self._reschedule(m, delay),
                    dead_letter=lambda code, m=message: self._receiver.dead_letter_message(
                        m, reason=code
                    ),
                )

    async def _retry(self, message, delay: float) -> None:
        if self._receiver is None:
            raise RuntimeError("broker is not started")
        if delay > 0:
            await asyncio.sleep(delay)
        await self._receiver.abandon_message(message)

    async def _reschedule(self, message, delay: float) -> None:
        """Delay a busy event without using a delivery attempt.

        Abandoning increments the Service Bus delivery count. A scheduled copy
        starts again at 1, so a live lease cannot dead-letter a document that is
        still indexing. Schedule first, then complete the original.
        """
        if self._sender is None or self._receiver is None:
            raise RuntimeError("broker is not started")
        await self._sender.schedule_messages(
            _retry_copy(message),
            datetime.now(timezone.utc) + timedelta(seconds=delay),
        )
        await self._receiver.complete_message(message)


def build_broker(settings: Settings) -> KafkaBroker | ServiceBusBroker:
    if settings.broker_backend == "kafka":
        return KafkaBroker(settings.kafka_brokers, settings.kafka_topic, settings.kafka_group)
    return ServiceBusBroker(
        settings.servicebus_fqdn,
        settings.servicebus_queue,
        max_lock_renewal_duration=float(settings.claim_lease_seconds),
    )


async def run(broker, worker: WorkerLoop) -> None:
    try:
        await broker.start()
        async for delivery in broker.messages():
            try:
                await worker.handle(delivery)
            except Exception:
                logger.exception("failed to settle message")
    finally:
        await broker.stop()


def message_body(message) -> bytes:
    """Return a Service Bus message body as bytes."""
    body = message.body
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode()
    if isinstance(body, (bytearray, memoryview)):
        return bytes(body)
    if isinstance(body, Iterable):
        chunks: list[bytes] = []
        for chunk in body:
            if isinstance(chunk, str):
                chunks.append(chunk.encode())
            elif isinstance(chunk, (bytes, bytearray, memoryview)):
                chunks.append(bytes(chunk))
            else:
                raise TypeError("Service Bus body chunks must be bytes or str")
        return b"".join(chunks)
    return bytes(body)


# Backwards-compatible private alias used by older tests and helpers.
_message_body = message_body


def _retry_copy(message) -> ServiceBusMessage:
    copy = ServiceBusMessage(_message_body(message))
    if message.correlation_id:
        copy.correlation_id = str(message.correlation_id)
    copy.content_type = message.content_type
    copy.subject = message.subject
    copy.application_properties = dict(message.application_properties or {})
    if message.time_to_live is not None:
        copy.time_to_live = message.time_to_live
    return copy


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
