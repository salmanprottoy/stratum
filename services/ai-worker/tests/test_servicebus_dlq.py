from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from stratum_worker.config import ConfigError
from stratum_worker.dlq import (
    AdminSettings,
    DeadLetter,
    DeadLetterPage,
    ServiceBusDLQ,
    build_queue,
    decode_servicebus_dead_letter,
    dead_letters_json,
    format_table,
    parse_sequence_cursor,
    replay_all_servicebus,
    replay_document_servicebus,
    run,
)
from stratum_worker.events import DocumentUploaded
from tests.fakes import make_event


def encoded(event: DocumentUploaded) -> bytes:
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


def sb_message(
    event: DocumentUploaded | None = None,
    *,
    body: bytes | None = None,
    sequence_number: int = 1,
    reason: str | None = "blob_unavailable",
    delivery_count: int = 3,
    message_id: str | None = None,
    timestamp: datetime | None = None,
):
    return SimpleNamespace(
        body=body if body is not None else encoded(event),
        dead_letter_reason=reason,
        delivery_count=delivery_count,
        enqueued_time_utc=timestamp
        or datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc),
        sequence_number=sequence_number,
        message_id=message_id or f"msg-{sequence_number}",
    )


class FakeReceiver:
    def __init__(
        self,
        batches: list[list[object]] | None = None,
        peeks: list[list[object]] | None = None,
    ) -> None:
        self.batches = list(batches or [])
        self.peeks = list(peeks or [])
        self.completed: list[object] = []
        self.abandoned: list[object] = []
        self.peek_calls: list[tuple[int, dict]] = []
        self.receive_calls: list[tuple[int, float | None]] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.closed = True

    async def peek_messages(self, max_message_count: int = 1, **kwargs):
        self.peek_calls.append((max_message_count, dict(kwargs)))
        return self.peeks.pop(0) if self.peeks else []

    async def receive_messages(
        self, max_message_count: int = 1, max_wait_time: float | None = None
    ):
        self.receive_calls.append((max_message_count, max_wait_time))
        return self.batches.pop(0) if self.batches else []

    async def complete_message(self, message) -> None:
        self.completed.append(message)

    async def abandon_message(self, message) -> None:
        self.abandoned.append(message)


class FakeClient:
    def __init__(self, receiver: FakeReceiver) -> None:
        self.receiver = receiver
        self.kwargs: list[dict] = []

    def get_queue_receiver(self, **kwargs):
        self.kwargs.append(dict(kwargs))
        return self.receiver


class FakeStore:
    def __init__(
        self,
        results: dict[UUID, bool] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.results = results or {}
        self.error = error
        self.calls: list[tuple[UUID, UUID, str, str | None, bytes]] = []
        self.closed = False

    async def close(self) -> None:
        self.closed = True

    async def requeue(
        self,
        document_id: UUID,
        tenant_id: UUID,
        correlation_id: str,
        trace_parent: str | None,
        payload: bytes,
    ) -> bool:
        self.calls.append(
            (document_id, tenant_id, correlation_id, trace_parent, payload)
        )
        if self.error is not None:
            raise self.error
        return self.results.get(document_id, True)


def test_admin_settings_accepts_servicebus_backend(monkeypatch) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")
    monkeypatch.setenv("SERVICEBUS_QUEUE", "documents")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    settings = AdminSettings.from_env()

    assert settings.broker_backend == "servicebus"
    assert settings.servicebus_fqdn == "example.servicebus.windows.net"
    assert settings.servicebus_queue == "documents"
    queue = build_queue(settings)
    assert isinstance(queue, ServiceBusDLQ)
    assert queue.fqdn == "example.servicebus.windows.net"
    assert queue.queue == "documents"


def test_admin_settings_requires_servicebus_namespace(monkeypatch) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.delenv("SERVICEBUS_FQDN", raising=False)

    with pytest.raises(ConfigError):
        AdminSettings.from_env()


def test_admin_settings_rejects_unknown_backend(monkeypatch) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "rabbitmq")

    with pytest.raises(ConfigError):
        AdminSettings.from_env()


def test_parse_sequence_cursor_accepts_non_negative_sequence_numbers() -> None:
    assert parse_sequence_cursor(None) is None
    assert parse_sequence_cursor("") is None
    assert parse_sequence_cursor("42") == 42
    assert parse_sequence_cursor("0") == 0
    for raw in ("0:1", "-1", "abc", "1.5"):
        with pytest.raises(ValueError):
            parse_sequence_cursor(raw)


def test_decode_servicebus_dead_letter_reads_native_properties() -> None:
    event = make_event(b"data")
    message = sb_message(event, sequence_number=7, message_id="message-7")

    item = decode_servicebus_dead_letter(message)

    assert item.broker == "servicebus"
    assert item.partition is None
    assert item.offset is None
    assert item.sequence_number == 7
    assert item.message_id == "message-7"
    assert item.error_code == "blob_unavailable"
    assert item.attempt == 3
    assert item.event == event
    assert item.value == encoded(event)
    assert item.timestamp == datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)


def test_decode_servicebus_dead_letter_defaults_and_invalid_body() -> None:
    message = sb_message(
        body=b"not json",
        reason=None,
        delivery_count=0,
        sequence_number=2,
    )

    item = decode_servicebus_dead_letter(message)

    assert item.event is None
    assert item.error_code == "unknown"
    assert item.attempt == 1
    assert item.sequence_number == 2


def test_servicebus_table_and_json_show_sequence_and_message_id() -> None:
    event = make_event(b"data")
    item = decode_servicebus_dead_letter(sb_message(event, sequence_number=11))

    table = format_table([item])
    assert "SEQUENCE" in table
    assert "11" in table
    assert str(event.document_id) in table
    assert "blob_unavailable" in table

    payload = json.loads(dead_letters_json([item]))
    assert payload[0]["broker"] == "servicebus"
    assert payload[0]["sequence_number"] == 11
    assert payload[0]["message_id"] == "msg-11"
    assert payload[0]["document_id"] == str(event.document_id)
    assert payload[0]["partition"] is None
    assert payload[0]["offset"] is None


async def test_servicebus_list_page_uses_sequence_cursor_and_peeks_extra() -> None:
    first = sb_message(make_event(b"one"), sequence_number=5)
    second = sb_message(make_event(b"two"), sequence_number=7)
    third = sb_message(make_event(b"three"), sequence_number=9)
    receiver = FakeReceiver(peeks=[[first, second], [third]])
    client = FakeClient(receiver)
    queue = ServiceBusDLQ("example.servicebus.windows.net", "documents", client=client)

    page = await queue.list_page(limit=2, after="4", timeout=3.0)

    assert [item.sequence_number for item in page.items] == [5, 7]
    assert page.next_cursor == "9"
    assert page.remaining == 1
    assert page.timed_out is False
    assert receiver.peek_calls == [
        (2, {"sequence_number": 4, "timeout": 3.0}),
        (1, {"sequence_number": 8, "timeout": 3.0}),
    ]
    assert receiver.closed is True
    assert client.kwargs[0]["queue_name"] == "documents"


async def test_servicebus_list_page_without_more_returns_no_cursor() -> None:
    only = sb_message(make_event(b"one"), sequence_number=5)
    receiver = FakeReceiver(peeks=[[only], []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )

    page = await queue.list_page(limit=10)

    assert [item.sequence_number for item in page.items] == [5]
    assert page.next_cursor is None
    assert page.remaining == 0
    assert receiver.peek_calls[0][1] == {"timeout": 5.0}


async def test_servicebus_list_page_rejects_zero_limit() -> None:
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net", "documents", client=FakeClient(FakeReceiver())
    )

    with pytest.raises(ValueError):
        await queue.list_page(limit=0)


async def test_replay_all_servicebus_completes_only_replayed_messages() -> None:
    first = make_event(b"one")
    second = make_event(b"two")
    messages = [
        sb_message(first, sequence_number=1),
        sb_message(body=b"not json", sequence_number=2, reason="invalid_event"),
        sb_message(second, sequence_number=3),
    ]
    receiver = FakeReceiver(batches=[messages, []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    store = FakeStore({first.document_id: True, second.document_id: False})

    report = await replay_all_servicebus(queue, store, page_size=10, timeout=2.0)

    assert report.replayed == [first.document_id]
    assert report.skipped_not_failed == [second.document_id]
    assert report.skipped_invalid == 1
    assert report.failed == []
    assert report.scanned == 3
    assert report.incomplete is False
    assert receiver.completed == [messages[0]]
    assert receiver.abandoned == [messages[1], messages[2]]
    assert [call[0] for call in store.calls] == [first.document_id, second.document_id]
    assert receiver.closed is True


async def test_replay_all_servicebus_reports_store_failure_without_completing() -> None:
    event = make_event(b"data")
    message = sb_message(event, sequence_number=1)
    receiver = FakeReceiver(batches=[[message], []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    store = FakeStore(error=RuntimeError("database down"))

    report = await replay_all_servicebus(queue, store, page_size=10)

    assert report.replayed == []
    assert report.failed == [event.document_id]
    assert receiver.completed == []
    assert receiver.abandoned == [message]
    assert report.scanned == 1


async def test_replay_document_servicebus_replays_only_the_target() -> None:
    other = make_event(b"other")
    target = make_event(b"target")
    messages = [
        sb_message(other, sequence_number=1),
        sb_message(body=b"not json", sequence_number=2),
        sb_message(target, sequence_number=3),
        sb_message(other, sequence_number=4),
    ]
    receiver = FakeReceiver(batches=[messages, []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    store = FakeStore({target.document_id: True})

    report, found = await replay_document_servicebus(
        queue, store, target.document_id, page_size=10, timeout=2.0
    )

    assert found is True
    assert report.replayed == [target.document_id]
    assert report.failed == []
    assert report.scanned == 4
    assert receiver.completed == [messages[2]]
    assert receiver.abandoned == [messages[0], messages[1], messages[3]]
    assert [call[0] for call in store.calls] == [target.document_id]
    assert receiver.closed is True


async def test_replay_document_servicebus_reports_not_found() -> None:
    other = make_event(b"other")
    messages = [
        sb_message(other, sequence_number=1),
        sb_message(body=b"not json", sequence_number=2),
    ]
    receiver = FakeReceiver(batches=[messages, []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    store = FakeStore()

    report, found = await replay_document_servicebus(
        queue, store, uuid4(), page_size=10
    )

    assert found is False
    assert report.scanned == 2
    assert report.replayed == []
    assert report.incomplete is False
    assert store.calls == []
    assert receiver.completed == []
    assert receiver.abandoned == messages


def test_servicebus_replay_rejects_after_cursor(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")

    assert run(["replay", "--all", "--after", "5"]) == 2
    assert "after" in capsys.readouterr().err


def test_servicebus_list_rejects_kafka_cursor(monkeypatch, capsys) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")

    assert run(["list", "--after", "0:1"]) == 2
    assert "sequence" in capsys.readouterr().err


def test_kafka_rejects_sequence_cursor(monkeypatch, capsys) -> None:
    monkeypatch.delenv("BROKER_BACKEND", raising=False)

    assert run(["list", "--after", "42"]) == 2
    assert "PARTITION:OFFSET" in capsys.readouterr().err


def test_servicebus_list_cli_prints_json(monkeypatch, capsys) -> None:
    event = make_event(b"data")
    item = decode_servicebus_dead_letter(sb_message(event, sequence_number=3))

    class FakeQueue:
        async def list_page(self, limit, after=None, timeout=5.0):
            from stratum_worker.dlq import DeadLetterPage

            return DeadLetterPage([item], None, 0)

    monkeypatch.setattr("stratum_worker.dlq.build_queue", lambda settings: FakeQueue())

    assert run(["list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["sequence_number"] == 3
    assert payload[0]["document_id"] == str(event.document_id)


async def test_replay_all_servicebus_dedupes_redelivered_sequences() -> None:
    first = make_event(b"one")
    second = make_event(b"two")
    messages = [
        sb_message(first, sequence_number=1),
        sb_message(second, sequence_number=2),
    ]
    duplicate = sb_message(first, sequence_number=1)
    receiver = FakeReceiver(batches=[messages, [duplicate], []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    store = FakeStore()

    report = await replay_all_servicebus(queue, store, page_size=10)

    assert report.replayed == [first.document_id, second.document_id]
    assert report.scanned == 2
    assert report.incomplete is False
    assert [call[0] for call in store.calls] == [
        first.document_id,
        second.document_id,
    ]
    assert receiver.completed == messages
    assert receiver.abandoned == [duplicate]
    assert receiver.closed is True


async def test_replay_all_servicebus_marks_unseen_locked_messages_incomplete() -> None:
    event = make_event(b"one")
    handled = sb_message(event, sequence_number=1)
    locked = sb_message(make_event(b"locked"), sequence_number=2)
    receiver = FakeReceiver(batches=[[handled], []], peeks=[[locked]])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )

    report = await replay_all_servicebus(queue, FakeStore(), page_size=10)

    assert report.replayed == [event.document_id]
    assert report.incomplete is True
    assert receiver.abandoned == []


async def test_replay_document_servicebus_marks_unseen_locked_messages_incomplete() -> None:
    other = make_event(b"other")
    locked = sb_message(make_event(b"locked"), sequence_number=2)
    handled = sb_message(other, sequence_number=1)
    receiver = FakeReceiver(batches=[[handled], []], peeks=[[locked]])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )

    report, found = await replay_document_servicebus(
        queue, FakeStore(), uuid4(), page_size=10
    )

    assert found is False
    assert report.scanned == 1
    assert report.incomplete is True
    assert receiver.abandoned == [handled]


def test_servicebus_replay_dry_run_all_does_not_need_database(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    event = make_event(b"data")
    item = decode_servicebus_dead_letter(sb_message(event, sequence_number=1))

    class FakeQueue:
        async def list_page(self, limit, after=None, timeout=5.0):
            return DeadLetterPage([item], None, 0)

    monkeypatch.setattr("stratum_worker.dlq.build_queue", lambda settings: FakeQueue())

    assert run(["replay", "--all", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would requeue 1" in out
    assert "does not query document state" in out


def test_servicebus_replay_document_dry_run_pages_with_sequence_cursor(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    other = make_event(b"other")
    target = make_event(b"target")
    first = sb_message(other, sequence_number=1)
    invalid = sb_message(body=b"not json", sequence_number=2)
    wanted = sb_message(target, sequence_number=3)
    receiver = FakeReceiver(peeks=[[first, invalid], [wanted], [wanted], []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    monkeypatch.setattr("stratum_worker.dlq.build_queue", lambda settings: queue)

    assert run(["replay", "--document", str(target.document_id), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would requeue 1" in out
    assert receiver.peek_calls[0][1]["timeout"] == 5.0
    assert receiver.peek_calls[2][1]["sequence_number"] == 3


def test_servicebus_replay_all_cli_reports_replayed_and_failed(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")
    event = make_event(b"data")
    message = sb_message(event, sequence_number=1)

    def patch_repository(store: FakeStore) -> None:
        class FakeRepository:
            @classmethod
            async def connect(cls, database_url):
                cls.database_url = database_url
                return store

        monkeypatch.setattr("stratum_worker.dlq.Repository", FakeRepository)

    receiver = FakeReceiver(batches=[[message], []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    monkeypatch.setattr("stratum_worker.dlq.build_queue", lambda settings: queue)
    store = FakeStore({event.document_id: True})
    patch_repository(store)

    assert run(["replay", "--all"]) == 0
    assert "replayed 1" in capsys.readouterr().out
    assert receiver.completed == [message]
    assert store.closed is True

    failed_message = sb_message(event, sequence_number=1)
    failed_receiver = FakeReceiver(batches=[[failed_message], []])
    failed_queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(failed_receiver),
    )
    monkeypatch.setattr(
        "stratum_worker.dlq.build_queue", lambda settings: failed_queue
    )
    failed_store = FakeStore(error=RuntimeError("database down"))
    patch_repository(failed_store)

    assert run(["replay", "--all"]) == 1
    assert "failed 1" in capsys.readouterr().out
    assert failed_receiver.completed == []
    assert failed_receiver.abandoned == [failed_message]
    assert failed_store.closed is True


def test_servicebus_replay_document_cli_replays_only_target(
    monkeypatch, capsys
) -> None:
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.setenv("SERVICEBUS_FQDN", "example.servicebus.windows.net")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")
    other = make_event(b"other")
    target = make_event(b"target")
    messages = [
        sb_message(other, sequence_number=1),
        sb_message(target, sequence_number=2),
    ]
    receiver = FakeReceiver(batches=[messages, []])
    queue = ServiceBusDLQ(
        "example.servicebus.windows.net",
        "documents",
        client=FakeClient(receiver),
    )
    store = FakeStore({target.document_id: True})

    class FakeRepository:
        @classmethod
        async def connect(cls, database_url):
            cls.database_url = database_url
            return store

    monkeypatch.setattr("stratum_worker.dlq.Repository", FakeRepository)
    monkeypatch.setattr("stratum_worker.dlq.build_queue", lambda settings: queue)

    assert run(["replay", "--document", str(target.document_id)]) == 0
    assert "replayed 1" in capsys.readouterr().out
    assert receiver.completed == [messages[1]]
    assert receiver.abandoned == [messages[0]]
    assert [call[0] for call in store.calls] == [target.document_id]
    assert store.closed is True
