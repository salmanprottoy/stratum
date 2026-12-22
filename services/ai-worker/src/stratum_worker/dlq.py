from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from collections.abc import Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID, uuid4

from aiokafka import AIOKafkaConsumer
from azure.identity.aio import DefaultAzureCredential
from azure.servicebus import ServiceBusReceiveMode, ServiceBusSubQueue
from azure.servicebus.aio import ServiceBusClient

from .config import ConfigError
from .consumer import message_body
from .events import DocumentUploaded, InvalidEvent, parse_document_uploaded
from .repository import Repository

logger = logging.getLogger(__name__)

RETENTION_NOTE = (
    "Kafka keeps the DLQ topic for 30 days; Service Bus dead letters expire after "
    "the queue TTL (30 days in this deployment); outbox rows follow OUTBOX_RETENTION."
)
SERVICEBUS_PEEK_LIMIT = 250


@dataclass(frozen=True)
class AdminSettings:
    database_url: str = ""
    broker_backend: str = "kafka"
    kafka_brokers: list[str] = field(default_factory=lambda: ["localhost:19092"])
    kafka_topic: str = "documents.uploaded.v1"
    servicebus_fqdn: str = ""
    servicebus_queue: str = "documents"

    @classmethod
    def from_env(cls) -> AdminSettings:
        brokers = [
            broker.strip()
            for broker in os.getenv("KAFKA_BROKERS", "localhost:19092").split(",")
            if broker.strip()
        ]
        settings = cls(
            database_url=os.getenv("DATABASE_URL", "").strip(),
            broker_backend=_env("BROKER_BACKEND", "kafka"),
            kafka_brokers=brokers,
            kafka_topic=_env("KAFKA_TOPIC", "documents.uploaded.v1"),
            servicebus_fqdn=os.getenv("SERVICEBUS_FQDN", "").strip(),
            servicebus_queue=_env("SERVICEBUS_QUEUE", "documents"),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.broker_backend not in {"kafka", "servicebus"}:
            raise ConfigError("BROKER_BACKEND must be kafka or servicebus")
        if self.broker_backend == "kafka":
            if not self.kafka_brokers:
                raise ConfigError("KAFKA_BROKERS is required for the kafka backend")
            if not self.kafka_topic:
                raise ConfigError("KAFKA_TOPIC is required for the kafka backend")
        else:
            if not self.servicebus_fqdn:
                raise ConfigError(
                    "SERVICEBUS_FQDN is required for the servicebus backend"
                )
            if not self.servicebus_queue:
                raise ConfigError(
                    "SERVICEBUS_QUEUE is required for the servicebus backend"
                )
    def require_database(self) -> str:
        if not self.database_url:
            raise ConfigError("DATABASE_URL is required to replay events")
        return self.database_url


@dataclass(frozen=True)
class DeadLetter:
    partition: int | None
    offset: int | None
    timestamp: datetime | None
    key: bytes | None
    value: bytes
    error_code: str
    attempt: int
    event: DocumentUploaded | None
    broker: str = "kafka"
    sequence_number: int | None = None
    message_id: str | None = None


@dataclass(frozen=True)
class DeadLetterPage:
    items: list[DeadLetter]
    next_cursor: str | None
    remaining: int
    timed_out: bool = False


class DeadLetterSource(Protocol):
    async def list_page(
        self,
        limit: int = 100,
        after: str | None = None,
        timeout: float = 5.0,
    ) -> DeadLetterPage: ...


def parse_sequence_cursor(raw: str | None) -> int | None:
    """Parse a Service Bus sequence-number cursor."""
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if not text.isdigit():
        raise ValueError(
            f"invalid sequence cursor {raw!r}; use a non-negative sequence number"
        )
    return int(text)


def parse_cursor(raw: str | None) -> dict[int, int] | None:
    """Parse PARTITION:OFFSET[,PARTITION:OFFSET] into next offsets."""
    if raw is None or not raw.strip():
        return None
    positions: dict[int, int] = {}
    for part in raw.split(","):
        piece = part.strip()
        if not piece:
            raise ValueError("empty cursor entry")
        try:
            partition_text, offset_text = piece.split(":", 1)
            partition = int(partition_text)
            offset = int(offset_text)
        except ValueError as exc:
            raise ValueError(
                f"invalid cursor entry {piece!r}; use PARTITION:OFFSET"
            ) from exc
        if partition < 0 or offset < 0:
            raise ValueError("cursor values must be non-negative")
        if partition in positions:
            raise ValueError(f"duplicate partition {partition} in cursor")
        positions[partition] = offset
    return positions


def format_cursor(positions: dict[int, int]) -> str:
    return ",".join(
        f"{partition}:{positions[partition]}" for partition in sorted(positions)
    )


def page_note(page: DeadLetterPage) -> str | None:
    if page.timed_out and not page.items:
        note = "no events read; read timed out; some events may remain"
        if page.next_cursor is not None:
            note += f"; continue with --after {page.next_cursor}"
        return note
    if page.next_cursor is not None:
        total = len(page.items) + page.remaining
        note = (
            f"showing {len(page.items)} of at least {total}; "
            f"continue with --after {page.next_cursor}"
        )
        if page.timed_out:
            note += " (read timed out)"
        return note
    if page.timed_out:
        return (
            f"read timed out after {len(page.items)} events; "
            "some events may remain"
        )
    return None


class ReplayStore(Protocol):
    async def requeue(
        self,
        document_id: UUID,
        tenant_id: UUID,
        correlation_id: str,
        trace_parent: str | None,
        payload: bytes,
    ) -> bool: ...


@dataclass
class ReplayReport:
    replayed: list[UUID] = field(default_factory=list)
    would_replay: list[UUID] = field(default_factory=list)
    skipped_not_failed: list[UUID] = field(default_factory=list)
    skipped_invalid: int = 0
    failed: list[UUID] = field(default_factory=list)
    scanned: int = 0
    next_cursor: str | None = None
    incomplete: bool = False

    @property
    def skipped(self) -> int:
        return len(self.skipped_not_failed) + self.skipped_invalid


class DeadLetterAdmin:
    """Replay dead letters through the document state machine.

    A worker skips an INDEXED or FAILED row, so replay must first return the
    row to PENDING. The reset and a new outbox event commit together, so the
    relay publishes the event even if this process dies after the commit.
    """

    def __init__(self, store: ReplayStore) -> None:
        self.store = store

    async def replay_one(self, item: DeadLetter, report: ReplayReport) -> str:
        """Replay one dead letter and record the outcome in the report."""
        event = item.event
        if event is None:
            report.skipped_invalid += 1
            logger.warning(
                "skipping an invalid dead letter at %s",
                _dead_letter_location(item),
            )
            return "invalid"
        try:
            queued = await self.store.requeue(
                event.document_id,
                event.tenant_id,
                event.correlation_id,
                event.traceparent,
                item.value,
            )
        except Exception:
            logger.exception("replay failed for document %s", event.document_id)
            report.failed.append(event.document_id)
            return "failed"
        if not queued:
            report.skipped_not_failed.append(event.document_id)
            logger.info("skipping document %s: not FAILED", event.document_id)
            return "skipped_not_failed"
        report.replayed.append(event.document_id)
        return "replayed"

    async def replay(
        self, items: Sequence[DeadLetter], report: ReplayReport | None = None
    ) -> ReplayReport:
        report = report or ReplayReport()
        for item in items:
            await self.replay_one(item, report)
        return report


def format_report(report: ReplayReport, dry_run: bool = False) -> str:
    if dry_run:
        lines = [
            f"dry run: would requeue {len(report.would_replay)}; "
            f"skipped {report.skipped}",
            "dry run does not query document state; "
            "run without --dry-run for final skips",
        ]
    else:
        lines = [
            f"replayed {len(report.replayed)}; skipped {report.skipped}; "
            f"failed {len(report.failed)}"
        ]
    if report.skipped_not_failed:
        lines.append(
            f"skipped {len(report.skipped_not_failed)}: document is not FAILED "
            "(already PENDING, INDEXED, in flight or missing)"
        )
    if report.skipped_invalid:
        lines.append(f"skipped {report.skipped_invalid}: event does not parse")
    if report.failed:
        lines.append(f"failed {len(report.failed)}: database error")
    if report.incomplete:
        hint = (
            f"; continue with --after {report.next_cursor}"
            if report.next_cursor is not None
            else ""
        )
        lines.append(
            "the read did not reach the DLQ end; some events may remain; "
            f"retry with a larger --timeout or later{hint}"
        )
    elif report.next_cursor is not None:
        lines.append(
            f"some events remain; continue with --after {report.next_cursor}"
        )
    return "\n".join(lines)


async def replay_all(
    queue: DeadLetterSource,
    store: ReplayStore | None,
    *,
    page_size: int = 100,
    after: str | None = None,
    dry_run: bool = False,
    timeout: float = 5.0,
) -> ReplayReport:
    """Walk every page and replay each event once through the outbox."""
    if page_size < 1:
        raise ValueError("page size must be at least 1")
    if not dry_run and store is None:
        raise ValueError("a store is required unless this is a dry run")
    admin = None if dry_run else DeadLetterAdmin(store)  # type: ignore[arg-type]
    report = ReplayReport()
    cursor = after
    while True:
        page = await queue.list_page(page_size, after=cursor, timeout=timeout)
        report.scanned += len(page.items)
        if dry_run:
            for item in page.items:
                if item.event is None:
                    report.skipped_invalid += 1
                else:
                    report.would_replay.append(item.event.document_id)
        else:
            await admin.replay(page.items, report)  # type: ignore[union-attr]
        if page.timed_out:
            report.incomplete = True
            report.next_cursor = page.next_cursor
            break
        if page.next_cursor is None:
            break
        if not page.items:
            report.incomplete = True
            report.next_cursor = page.next_cursor
            break
        cursor = page.next_cursor
    return report


async def replay_document(
    queue: DeadLetterSource,
    store: ReplayStore | None,
    document_id: UUID,
    *,
    page_size: int = 100,
    after: str | None = None,
    dry_run: bool = False,
    timeout: float = 5.0,
) -> tuple[ReplayReport, bool]:
    """Scan pages until the document is found, then replay its first event."""
    if page_size < 1:
        raise ValueError("page size must be at least 1")
    if not dry_run and store is None:
        raise ValueError("a store is required unless this is a dry run")
    admin = None if dry_run else DeadLetterAdmin(store)  # type: ignore[arg-type]
    report = ReplayReport()
    cursor = after
    while True:
        page = await queue.list_page(page_size, after=cursor, timeout=timeout)
        report.scanned += len(page.items)
        matches = [
            item
            for item in page.items
            if item.event is not None and item.event.document_id == document_id
        ]
        if matches:
            if dry_run:
                report.would_replay.extend(
                    item.event.document_id for item in matches  # type: ignore[union-attr]
                )
            else:
                await admin.replay(matches, report)  # type: ignore[union-attr]
            return report, True
        if page.timed_out:
            report.incomplete = True
            report.next_cursor = page.next_cursor
            return report, False
        if page.next_cursor is None:
            return report, False
        if not page.items:
            report.incomplete = True
            report.next_cursor = page.next_cursor
            return report, False
        cursor = page.next_cursor


def decode_servicebus_dead_letter(message: Any) -> DeadLetter:
    """Decode one native Service Bus dead-letter message."""
    body = getattr(message, "body", None)
    value = b"" if body is None else message_body(message)
    reason = getattr(message, "dead_letter_reason", None)
    code = str(reason) if reason else "unknown"
    attempt = max(1, int(getattr(message, "delivery_count", None) or 1))
    timestamp = getattr(message, "enqueued_time_utc", None)
    if timestamp is not None and timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    try:
        event = parse_document_uploaded(value)
    except InvalidEvent:
        event = None
    sequence = getattr(message, "sequence_number", None)
    message_id = getattr(message, "message_id", None)
    return DeadLetter(
        partition=None,
        offset=None,
        timestamp=timestamp,
        key=None,
        value=value,
        error_code=code,
        attempt=attempt,
        event=event,
        broker="servicebus",
        sequence_number=int(sequence) if sequence is not None else None,
        message_id=str(message_id) if message_id is not None else None,
    )


class ServiceBusDLQ:
    """Read and replay the native Service Bus dead-letter queue."""

    def __init__(
        self,
        fqdn: str,
        queue: str = "documents",
        *,
        client: ServiceBusClient | None = None,
    ) -> None:
        if not fqdn and client is None:
            raise ValueError("Service Bus fully qualified namespace is required")
        if not queue:
            raise ValueError("Service Bus queue is required")
        self.fqdn = fqdn
        self.queue = queue
        self._client = client

    @asynccontextmanager
    async def _receiver(self):
        client = self._client
        credential = None
        close_client = False
        if client is None:
            credential = DefaultAzureCredential()
            client = ServiceBusClient(self.fqdn, credential)
            close_client = True
        try:
            async with client.get_queue_receiver(
                queue_name=self.queue,
                sub_queue=ServiceBusSubQueue.DEAD_LETTER,
                receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            ) as receiver:
                yield receiver
        finally:
            if close_client:
                await client.close()
            if credential is not None:
                await credential.close()

    async def list(
        self, limit: int = 100, timeout: float = 5.0
    ) -> list[DeadLetter]:
        """Peek one page. Use list_page for the cursor."""
        page = await self.list_page(limit, timeout=timeout)
        return page.items

    async def list_page(
        self,
        limit: int = 100,
        after: str | None = None,
        timeout: float = 5.0,
    ) -> DeadLetterPage:
        """Peek the DLQ from a sequence cursor without locking messages."""
        if limit < 1:
            raise ValueError("limit must be at least 1")
        cursor = parse_sequence_cursor(after)
        peek_limit = min(limit, SERVICEBUS_PEEK_LIMIT)
        operation_timeout = max(timeout, 0.1)
        async with self._receiver() as receiver:
            options: dict[str, Any] = {
                "max_message_count": peek_limit,
                "timeout": operation_timeout,
            }
            if cursor is not None and cursor > 0:
                options["sequence_number"] = cursor
            messages = await receiver.peek_messages(**options)
            items = [decode_servicebus_dead_letter(message) for message in messages]
            next_cursor = None
            remaining = 0
            if items:
                # A peek can return fewer messages than requested. Probe the
                # next sequence number so the caller still gets a cursor.
                last = max(item.sequence_number or 0 for item in items)
                extra = await receiver.peek_messages(
                    max_message_count=1,
                    sequence_number=last + 1,
                    timeout=operation_timeout,
                )
                if extra:
                    extra_sequence = getattr(extra[0], "sequence_number", None)
                    next_cursor = str(
                        extra_sequence if extra_sequence is not None else last + 1
                    )
                    remaining = 1
            return DeadLetterPage(items, next_cursor, remaining)


async def _has_unseen_dead_letters(
    receiver: Any, seen: set[int], timeout: float
) -> bool:
    """Peek the remaining DLQ and report messages not handled by this scan."""
    cursor = 1
    operation_timeout = max(timeout, 0.1)
    while True:
        # Pass sequence_number explicitly: after receives, the SDK otherwise
        # peeks from the last received sequence and misses earlier locked ones.
        options: dict[str, Any] = {
            "max_message_count": SERVICEBUS_PEEK_LIMIT,
            "sequence_number": cursor,
            "timeout": operation_timeout,
        }
        messages = await receiver.peek_messages(**options)
        if not messages:
            return False
        last: int | None = None
        for message in messages:
            sequence = getattr(message, "sequence_number", None)
            if sequence is None:
                return True
            number = int(sequence)
            if number not in seen:
                return True
            last = number if last is None else max(last, number)
        if last is None:
            return False
        extra = await receiver.peek_messages(
            max_message_count=1,
            sequence_number=last + 1,
            timeout=operation_timeout,
        )
        if not extra:
            return False
        extra_sequence = getattr(extra[0], "sequence_number", None)
        if extra_sequence is None:
            return True
        next_number = int(extra_sequence)
        if next_number not in seen:
            return True
        cursor = next_number


async def _scan_servicebus(
    queue: ServiceBusDLQ,
    store: ReplayStore,
    *,
    page_size: int,
    timeout: float,
    document_id: UUID | None = None,
) -> tuple[ReplayReport, bool]:
    admin = DeadLetterAdmin(store)
    report = ReplayReport()
    seen: set[int] = set()
    found = False
    async with queue._receiver() as receiver:
        unsettled: list[Any] = []
        try:
            while True:
                messages = await receiver.receive_messages(
                    max_message_count=page_size,
                    max_wait_time=max(timeout, 0.1),
                )
                if not messages:
                    break
                fresh = []
                for message in messages:
                    sequence = getattr(message, "sequence_number", None)
                    if sequence is not None:
                        key = int(sequence)
                        if key in seen:
                            unsettled.append(message)
                            continue
                        seen.add(key)
                    fresh.append(message)
                if not fresh:
                    # A duplicate-only batch usually means a lock expired and
                    # skipped messages were redelivered. Stop instead of
                    # spinning; the post-scan peek detects unseen messages.
                    break
                report.scanned += len(fresh)
                candidates: list[tuple[Any, DeadLetter]] = []
                for message in fresh:
                    item = decode_servicebus_dead_letter(message)
                    if document_id is not None:
                        if (
                            item.event is not None
                            and item.event.document_id == document_id
                        ):
                            candidates.append((message, item))
                        else:
                            unsettled.append(message)
                    else:
                        candidates.append((message, item))
                if not candidates:
                    continue
                for message, item in candidates:
                    outcome = await admin.replay_one(item, report)
                    if outcome == "replayed":
                        await receiver.complete_message(message)
                    else:
                        unsettled.append(message)
                if document_id is not None:
                    found = True
                    break
        finally:
            for message in unsettled:
                with suppress(Exception):
                    await receiver.abandon_message(message)
        if (document_id is None or not found) and await _has_unseen_dead_letters(
            receiver, seen, timeout
        ):
            report.incomplete = True
    return report, found


async def replay_all_servicebus(
    queue: ServiceBusDLQ,
    store: ReplayStore | None,
    *,
    page_size: int = 100,
    timeout: float = 5.0,
) -> ReplayReport:
    """Receive the native DLQ and complete only messages that were replayed.

    Skipped, invalid and failed messages stay in the DLQ. They stay locked
    during the scan, then are abandoned before return so they become visible
    immediately for a later run. If messages remain that this scan did not
    see (for example, a message locked by another receiver), the report is
    marked incomplete.
    """
    if page_size < 1:
        raise ValueError("page size must be at least 1")
    if store is None:
        raise ValueError("a store is required unless this is a dry run")
    report, _ = await _scan_servicebus(
        queue, store, page_size=page_size, timeout=timeout
    )
    return report


async def replay_document_servicebus(
    queue: ServiceBusDLQ,
    store: ReplayStore | None,
    document_id: UUID,
    *,
    page_size: int = 100,
    timeout: float = 5.0,
) -> tuple[ReplayReport, bool]:
    """Receive the native DLQ until one document is found, then replay it."""
    if page_size < 1:
        raise ValueError("page size must be at least 1")
    if store is None:
        raise ValueError("a store is required unless this is a dry run")
    return await _scan_servicebus(
        queue,
        store,
        page_size=page_size,
        timeout=timeout,
        document_id=document_id,
    )


class KafkaDLQ:
    """Read the worker-owned <topic>.dlq topic."""

    def __init__(self, brokers: list[str], topic: str) -> None:
        if not brokers:
            raise ValueError("at least one Kafka broker is required")
        if not topic:
            raise ValueError("Kafka topic is required")
        self.brokers = brokers
        self.topic = topic
        self.dlq_topic = f"{topic}.dlq"

    async def list(self, limit: int = 100, timeout: float = 5.0) -> list[DeadLetter]:
        """Read one page. Use list_page for the cursor."""
        page = await self.list_page(limit, timeout=timeout)
        return page.items

    async def list_page(
        self,
        limit: int = 100,
        after: str | None = None,
        timeout: float = 5.0,
    ) -> DeadLetterPage:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        cursor = parse_cursor(after)
        # A short-lived group reads without committing. A unique group avoids
        # stealing partitions from a second operator who runs the command at
        # the same time.
        consumer = AIOKafkaConsumer(
            self.dlq_topic,
            bootstrap_servers=self.brokers,
            group_id=f"stratum-dlq-admin-{uuid4().hex}",
            auto_offset_reset="earliest",
            enable_auto_commit=False,
        )
        await consumer.start()
        try:
            deadline = time.monotonic() + max(timeout, 0.1)
            assignment = await self._wait_for_assignment(consumer, deadline)
            if not assignment:
                return DeadLetterPage([], after, 0, timed_out=True)

            partitions = list(assignment)
            beginning = await consumer.beginning_offsets(partitions)
            for tp in partitions:
                start = beginning.get(tp, 0)
                if cursor is not None and tp.partition in cursor:
                    start = max(start, cursor[tp.partition])
                consumer.seek(tp, start)

            ends = await consumer.end_offsets(partitions)
            items: list[DeadLetter] = []
            timed_out = False
            while len(items) < limit:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    timed_out = True
                    break
                batches = await consumer.getmany(
                    timeout_ms=max(1, int(min(remaining_time, 0.25) * 1000)),
                    max_records=limit - len(items),
                )
                if not any(batches.values()):
                    positions = {}
                    for tp in partitions:
                        positions[tp] = await consumer.position(tp)
                    if all(positions[tp] >= ends.get(tp, 0) for tp in partitions):
                        break
                    continue
                for messages in batches.values():
                    for message in messages:
                        items.append(
                            decode_dead_letter(
                                partition=message.partition,
                                offset=message.offset,
                                timestamp_ms=message.timestamp,
                                key=message.key,
                                value=message.value,
                                headers=message.headers,
                            )
                        )
                        if len(items) >= limit:
                            break
                    if len(items) >= limit:
                        break

            positions = {}
            for tp in partitions:
                positions[tp] = await consumer.position(tp)
            ends_after = await consumer.end_offsets(partitions)
            unread = sum(
                max(0, ends_after.get(tp, 0) - positions[tp])
                for tp in partitions
            )
            next_cursor = (
                format_cursor({tp.partition: positions[tp] for tp in partitions})
                if unread > 0
                else None
            )
            return DeadLetterPage(
                items,
                next_cursor,
                unread,
                timed_out=timed_out and unread > 0,
            )
        finally:
            await consumer.stop()

    async def _wait_for_assignment(
        self, consumer: AIOKafkaConsumer, deadline: float
    ) -> set:
        while time.monotonic() < deadline:
            if consumer.assignment():
                return set(consumer.assignment())
            await consumer.getmany(timeout_ms=200, max_records=1)
        return set(consumer.assignment())


def decode_dead_letter(
    partition: int,
    offset: int,
    timestamp_ms: int | None,
    key: bytes | None,
    value: bytes,
    headers: Sequence[tuple[str, bytes]] | Sequence[tuple[bytes, bytes]] | None,
) -> DeadLetter:
    code = _text(_header(headers, "x-error-code")) or "unknown"
    attempt = _attempt(_header(headers, "x-attempt"))
    timestamp = None
    if timestamp_ms is not None and timestamp_ms >= 0:
        timestamp = datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc)
    try:
        event = parse_document_uploaded(value)
    except InvalidEvent:
        event = None
    return DeadLetter(
        partition=partition,
        offset=offset,
        timestamp=timestamp,
        key=key,
        value=value,
        error_code=code,
        attempt=attempt,
        event=event,
    )


def format_table(items: Sequence[DeadLetter]) -> str:
    if not items:
        return "no dead-lettered events"
    if items[0].broker == "servicebus":
        header = (
            f"{'SEQUENCE':>14}  {'DOCUMENT':36}  "
            f"{'ERROR':24}  {'ATTEMPT':>7}  TIME"
        )
        rows = [header]
        for item in items:
            document = str(item.event.document_id) if item.event else "-"
            sequence = (
                str(item.sequence_number)
                if item.sequence_number is not None
                else "-"
            )
            stamp = (
                item.timestamp.isoformat(timespec="seconds")
                if item.timestamp
                else "-"
            )
            rows.append(
                f"{sequence:>14}  {document:36}  "
                f"{item.error_code:24}  {item.attempt:>7}  {stamp}"
            )
        return "\n".join(rows)
    header = (
        f"{'PARTITION':>9}  {'OFFSET':>8}  {'DOCUMENT':36}  "
        f"{'ERROR':24}  {'ATTEMPT':>7}  TIME"
    )
    rows = [header]
    for item in items:
        document = str(item.event.document_id) if item.event else "-"
        stamp = item.timestamp.isoformat(timespec="seconds") if item.timestamp else "-"
        rows.append(
            f"{item.partition:>9}  {item.offset:>8}  {document:36}  "
            f"{item.error_code:24}  {item.attempt:>7}  {stamp}"
        )
    return "\n".join(rows)


def dead_letters_json(items: Sequence[DeadLetter]) -> str:
    payload = []
    for item in items:
        entry = {
            "partition": item.partition,
            "offset": item.offset,
            "timestamp": item.timestamp.isoformat() if item.timestamp else None,
            "document_id": str(item.event.document_id) if item.event else None,
            "tenant_id": str(item.event.tenant_id) if item.event else None,
            "event_id": str(item.event.event_id) if item.event else None,
            "error_code": item.error_code,
            "attempt": item.attempt,
        }
        if item.broker == "servicebus":
            entry["broker"] = item.broker
            entry["sequence_number"] = item.sequence_number
            entry["message_id"] = item.message_id
        payload.append(entry)
    return json.dumps(payload, indent=2)


def _page_size(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _seconds(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return value


def _cursor_argument(raw: str) -> str:
    try:
        parse_cursor(raw)
    except ValueError as kafka_error:
        try:
            parse_sequence_cursor(raw)
        except ValueError as sequence_error:
            raise argparse.ArgumentTypeError(
                "invalid cursor; use PARTITION:OFFSET,... for Kafka "
                "or a sequence number for Service Bus"
            ) from sequence_error
    return raw


def build_queue(settings: AdminSettings) -> KafkaDLQ | ServiceBusDLQ:
    if settings.broker_backend == "servicebus":
        return ServiceBusDLQ(settings.servicebus_fqdn, settings.servicebus_queue)
    return KafkaDLQ(settings.kafka_brokers, settings.kafka_topic)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stratum-dlq",
        description="List and replay Kafka and Service Bus dead-letter events.",
        epilog=RETENTION_NOTE,
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    list_parser = subcommands.add_parser("list", help="list dead-letter events")
    list_parser.add_argument(
        "--limit", type=_page_size, default=100, metavar="N", help="events per page"
    )
    list_parser.add_argument(
        "--after",
        type=_cursor_argument,
        default=None,
        metavar="PARTITION:OFFSET,...|SEQUENCE",
        help="continue after a cursor printed by an earlier page",
    )
    list_parser.add_argument(
        "--timeout",
        type=_seconds,
        default=5.0,
        metavar="SECONDS",
        help="seconds to wait for one page",
    )
    list_parser.add_argument("--json", action="store_true", dest="as_json")

    replay_parser = subcommands.add_parser("replay", help="requeue dead-letter events")
    target = replay_parser.add_mutually_exclusive_group(required=True)
    target.add_argument(
        "--all",
        action="store_true",
        help="walk and replay the whole DLQ, page by page",
    )
    target.add_argument(
        "--document", type=UUID, metavar="UUID", help="find and replay one document"
    )
    replay_parser.add_argument(
        "--limit", type=_page_size, default=100, metavar="N", help="events per page"
    )
    replay_parser.add_argument(
        "--after",
        type=_cursor_argument,
        default=None,
        metavar="PARTITION:OFFSET,...|SEQUENCE",
        help=(
            "continue after a cursor printed by an earlier Kafka page "
            "(not supported for Service Bus replay)"
        ),
    )
    replay_parser.add_argument(
        "--timeout",
        type=_seconds,
        default=5.0,
        metavar="SECONDS",
        help="seconds to wait for one page",
    )
    replay_parser.add_argument(
        "--dry-run", action="store_true", help="show what would be replayed"
    )
    return parser


def _validate_cursor(queue: KafkaDLQ | ServiceBusDLQ, after: str | None) -> None:
    if after is None:
        return
    try:
        if isinstance(queue, ServiceBusDLQ):
            parse_sequence_cursor(after)
        else:
            parse_cursor(after)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


async def _list(
    settings: AdminSettings,
    limit: int,
    as_json: bool,
    after: str | None,
    timeout: float,
) -> int:
    queue = build_queue(settings)
    _validate_cursor(queue, after)
    page = await queue.list_page(limit, after=after, timeout=timeout)
    if as_json:
        print(dead_letters_json(page.items))
    elif not page.items and (page.next_cursor is not None or page.timed_out):
        print("no events read in this page")
    else:
        print(format_table(page.items))
    note = page_note(page)
    if note is not None:
        print(note, file=sys.stderr)
    return 1 if page.timed_out and not page.items else 0


async def _replay(
    settings: AdminSettings,
    document_id: UUID | None,
    limit: int,
    dry_run: bool,
    after: str | None,
    timeout: float,
) -> int:
    database_url = None if dry_run else settings.require_database()
    queue = build_queue(settings)
    _validate_cursor(queue, after)
    if isinstance(queue, ServiceBusDLQ) and not dry_run and after is not None:
        raise ConfigError(
            "--after is not supported for Service Bus replay; "
            "replay consumes the dead-letter queue from the head"
        )
    store = None if dry_run else await Repository.connect(database_url)
    try:
        if document_id is None:
            if dry_run:
                report = await replay_all(
                    queue,
                    None,
                    page_size=limit,
                    after=after,
                    dry_run=True,
                    timeout=timeout,
                )
            elif isinstance(queue, ServiceBusDLQ):
                report = await replay_all_servicebus(
                    queue, store, page_size=limit, timeout=timeout
                )
            else:
                report = await replay_all(
                    queue,
                    store,
                    page_size=limit,
                    after=after,
                    dry_run=False,
                    timeout=timeout,
                )
            print(format_report(report, dry_run=dry_run))
            return 1 if report.failed or report.incomplete else 0

        if dry_run:
            report, found = await replay_document(
                queue,
                None,
                document_id,
                page_size=limit,
                after=after,
                dry_run=True,
                timeout=timeout,
            )
        elif isinstance(queue, ServiceBusDLQ):
            report, found = await replay_document_servicebus(
                queue, store, document_id, page_size=limit, timeout=timeout
            )
        else:
            report, found = await replay_document(
                queue,
                store,
                document_id,
                page_size=limit,
                after=after,
                dry_run=False,
                timeout=timeout,
            )
        if not found:
            print(
                f"no matching dead-lettered events; scanned {report.scanned} events"
            )
            if report.incomplete:
                print(format_report(report, dry_run=dry_run), file=sys.stderr)
                return 1
            return 0
        print(format_report(report, dry_run=dry_run))
        return 1 if report.failed or report.incomplete else 0
    finally:
        if store is not None:
            await store.close()


def run(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    try:
        settings = AdminSettings.from_env()
        if args.command == "list":
            return asyncio.run(
                _list(settings, args.limit, args.as_json, args.after, args.timeout)
            )
        return asyncio.run(
            _replay(
                settings,
                args.document,
                args.limit,
                args.dry_run,
                args.after,
                args.timeout,
            )
        )
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


def main() -> None:
    raise SystemExit(run())


def _dead_letter_location(item: DeadLetter) -> str:
    if item.broker == "servicebus":
        return f"sequence {item.sequence_number}"
    return f"offset {item.offset}"


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def _header(
    headers: Sequence[tuple[str, bytes]] | Sequence[tuple[bytes, bytes]] | None,
    name: str,
) -> bytes | None:
    for key, value in headers or []:
        if key == name:
            return value
        if isinstance(key, bytes) and key.decode(errors="ignore") == name:
            return value
    return None


def _text(raw: bytes | None) -> str | None:
    if not raw:
        return None
    try:
        return raw.decode()
    except UnicodeDecodeError:
        return None


def _attempt(raw: bytes | None) -> int:
    try:
        return max(1, int((raw or b"").decode()))
    except (ValueError, UnicodeDecodeError):
        return 1


if __name__ == "__main__":
    main()
