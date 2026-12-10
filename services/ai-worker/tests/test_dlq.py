from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from stratum_worker.dlq import (
    DeadLetter,
    DeadLetterAdmin,
    DeadLetterPage,
    ReplayReport,
    build_parser,
    decode_dead_letter,
    format_cursor,
    format_report,
    format_table,
    page_note,
    parse_cursor,
    replay_all,
    replay_document,
    run,
)
from tests.fakes import make_event


def encoded(event) -> bytes:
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


def item_for(
    event=None,
    *,
    value: bytes | None = None,
    code: str = "blob_unavailable",
    attempt: int = 3,
    offset: int = 4,
) -> DeadLetter:
    if event is not None:
        value = encoded(event)
    return decode_dead_letter(
        partition=0,
        offset=offset,
        timestamp_ms=1_765_000_000_000,
        key=str(event.document_id).encode() if event is not None else None,
        value=value or b"",
        headers=[
            ("x-error-code", code.encode()),
            ("x-attempt", str(attempt).encode()),
        ],
    )


def test_decode_reads_the_error_code_attempt_and_document() -> None:
    event = make_event(b"data")

    item = item_for(event, offset=7)

    assert item.partition == 0
    assert item.offset == 7
    assert item.error_code == "blob_unavailable"
    assert item.attempt == 3
    assert item.event == event
    assert item.timestamp == datetime.fromtimestamp(1_765_000_000, tz=timezone.utc)


def test_decode_keeps_an_invalid_body_without_an_event() -> None:
    item = item_for(value=b"not json")

    assert item.event is None
    assert item.error_code == "blob_unavailable"


def test_decode_defaults_missing_headers() -> None:
    item = decode_dead_letter(0, 1, None, None, b"{}", [])

    assert item.error_code == "unknown"
    assert item.attempt == 1
    assert item.timestamp is None
    assert item.event is None


def test_table_names_the_document_and_the_error() -> None:
    event = make_event(b"data")
    item = item_for(event)

    table = format_table([item])

    assert "DOCUMENT" in table
    assert str(event.document_id) in table
    assert "blob_unavailable" in table
    assert "3" in table


def test_empty_table_says_so() -> None:
    assert format_table([]) == "no dead-lettered events"


def test_cursor_round_trips_through_the_cli_format() -> None:
    assert parse_cursor("0:100,1:50") == {0: 100, 1: 50}
    assert format_cursor({1: 50, 0: 100}) == "0:100,1:50"
    assert parse_cursor(None) is None


def test_cursor_rejects_bad_values() -> None:
    with pytest.raises(ValueError):
        parse_cursor("bad")
    with pytest.raises(ValueError):
        parse_cursor("0:1,0:2")
    with pytest.raises(ValueError):
        parse_cursor("-1:0")


def test_page_note_says_how_to_continue() -> None:
    page = DeadLetterPage([item_for(make_event(b"data"))] * 100, "0:100", 20)

    assert page_note(page) == (
        "showing 100 of at least 120; continue with --after 0:100"
    )


def test_page_note_is_silent_for_a_complete_page() -> None:
    assert page_note(DeadLetterPage([], None, 0)) is None


def test_page_note_marks_a_timeout() -> None:
    note = page_note(DeadLetterPage([], "0:0", 5, timed_out=True))

    assert note is not None
    assert "no events read" in note
    assert "timed out" in note
    assert "--after 0:0" in note


def test_page_note_marks_a_timeout_without_a_cursor() -> None:
    note = page_note(DeadLetterPage([], None, 0, timed_out=True))

    assert note == "no events read; read timed out; some events may remain"


class FakeStore:
    def __init__(self, requeue: bool = True, error: Exception | None = None) -> None:
        self.requeue_result = requeue
        self.error = error
        self.calls: list[tuple[UUID, UUID, str, str | None, bytes]] = []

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
        return self.requeue_result


class FakePagedQueue:
    def __init__(self, pages: list[DeadLetterPage]) -> None:
        self.pages = list(pages)
        self.calls: list[tuple[int, str | None]] = []

    async def list_page(
        self, limit: int, after: str | None = None, timeout: float = 5.0
    ) -> DeadLetterPage:
        self.calls.append((limit, after))
        return self.pages.pop(0)


async def test_replay_queues_the_document_and_its_original_payload() -> None:
    event = make_event(b"data")
    item = item_for(event)
    store = FakeStore()

    report = await DeadLetterAdmin(store).replay([item])

    assert report.replayed == [event.document_id]
    assert report.skipped == 0
    assert report.failed == []
    assert store.calls == [
        (
            event.document_id,
            event.tenant_id,
            event.correlation_id,
            event.traceparent,
            encoded(event),
        )
    ]


async def test_replay_skips_a_document_that_is_not_failed() -> None:
    event = make_event(b"data")
    item = item_for(event)
    store = FakeStore(requeue=False)

    report = await DeadLetterAdmin(store).replay([item])

    assert report.replayed == []
    assert report.skipped_not_failed == [event.document_id]
    assert report.skipped == 1
    assert len(store.calls) == 1


async def test_replay_skips_an_event_that_does_not_parse() -> None:
    item = item_for(value=b"not json")
    store = FakeStore()

    report = await DeadLetterAdmin(store).replay([item])

    assert report.replayed == []
    assert report.skipped_invalid == 1
    assert report.skipped == 1
    assert store.calls == []


async def test_replay_reports_a_store_failure() -> None:
    event = make_event(b"data")
    item = item_for(event)
    store = FakeStore(error=RuntimeError("db down"))

    report = await DeadLetterAdmin(store).replay([item])

    assert report.replayed == []
    assert report.failed == [event.document_id]


async def test_replay_all_walks_every_page() -> None:
    events = [make_event(b"data") for _ in range(5)]
    queue = FakePagedQueue(
        [
            DeadLetterPage(
                [item_for(event, offset=index) for index, event in enumerate(events[:3])],
                "0:3",
                2,
            ),
            DeadLetterPage(
                [
                    item_for(event, offset=index)
                    for index, event in enumerate(events[3:], start=3)
                ],
                None,
                0,
            ),
        ]
    )
    store = FakeStore()

    report = await replay_all(queue, store, page_size=3)

    assert report.replayed == [event.document_id for event in events]
    assert report.scanned == 5
    assert queue.calls == [(3, None), (3, "0:3")]


async def test_replay_all_dry_run_visits_every_page_without_a_store() -> None:
    events = [make_event(b"data") for _ in range(3)]
    queue = FakePagedQueue(
        [
            DeadLetterPage([item_for(events[0])], "0:1", 2),
            DeadLetterPage(
                [item_for(events[1], offset=1), item_for(events[2], offset=2)],
                None,
                0,
            ),
        ]
    )

    report = await replay_all(queue, None, page_size=1, dry_run=True)

    assert report.would_replay == [event.document_id for event in events]
    assert report.replayed == []
    assert report.scanned == 3


async def test_replay_document_finds_a_tail_event() -> None:
    events = [make_event(b"data") for _ in range(5)]
    queue = FakePagedQueue(
        [
            DeadLetterPage(
                [item_for(event, offset=index) for index, event in enumerate(events[:3])],
                "0:3",
                2,
            ),
            DeadLetterPage(
                [
                    item_for(event, offset=index)
                    for index, event in enumerate(events[3:], start=3)
                ],
                None,
                0,
            ),
        ]
    )
    store = FakeStore()
    target = events[4]

    report, found = await replay_document(
        queue, store, target.document_id, page_size=3
    )

    assert found is True
    assert report.replayed == [target.document_id]
    assert report.scanned == 5
    assert queue.calls == [(3, None), (3, "0:3")]
    assert len(store.calls) == 1


async def test_replay_all_stops_with_the_cursor_after_a_timeout() -> None:
    event = make_event(b"data")
    queue = FakePagedQueue(
        [
            DeadLetterPage([item_for(event)], "0:1", 2),
            DeadLetterPage([], "0:1", 2, timed_out=True),
        ]
    )

    report = await replay_all(queue, FakeStore(), page_size=1)

    assert report.replayed == [event.document_id]
    assert report.next_cursor == "0:1"
    assert report.incomplete is True
    assert len(queue.calls) == 2


async def test_replay_all_marks_a_timeout_without_a_cursor_incomplete() -> None:
    queue = FakePagedQueue([DeadLetterPage([], None, 0, timed_out=True)])

    report = await replay_all(queue, None, page_size=100, dry_run=True)

    assert report.incomplete is True
    assert report.scanned == 0
    assert len(queue.calls) == 1


async def test_replay_document_marks_a_timeout_incomplete() -> None:
    queue = FakePagedQueue([DeadLetterPage([], "0:0", 0, timed_out=True)])

    report, found = await replay_document(
        queue, None, uuid4(), page_size=100, dry_run=True
    )

    assert found is False
    assert report.incomplete is True
    assert report.next_cursor == "0:0"


def test_report_labels_a_dry_run_as_an_attempt() -> None:
    report = ReplayReport(would_replay=[uuid4()])

    text = format_report(report, dry_run=True)

    assert "would requeue 1" in text
    assert "does not query document state" in text


def test_report_warns_when_the_read_did_not_finish() -> None:
    text = format_report(ReplayReport(incomplete=True, next_cursor="0:5"))

    assert "did not reach the DLQ end" in text
    assert "retry with a larger --timeout" in text
    assert "--after 0:5" in text


def test_report_explains_a_run_that_only_skips() -> None:
    document_id = uuid4()
    report = ReplayReport(skipped_not_failed=[document_id])

    text = format_report(report)

    assert "replayed 0; skipped 1; failed 0" in text
    assert "document is not FAILED" in text
    assert "PENDING, INDEXED, in flight or missing" in text


def test_replay_requires_all_or_a_document() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["replay"])


def test_replay_accepts_a_document_filter() -> None:
    document_id = uuid4()

    args = build_parser().parse_args(["replay", "--document", str(document_id)])

    assert args.document == document_id
    assert args.all is False
    assert args.after is None


def test_replay_all_is_explicit() -> None:
    args = build_parser().parse_args(["replay", "--all"])

    assert args.all is True
    assert args.document is None


def test_parser_accepts_a_cursor_and_a_page_size() -> None:
    args = build_parser().parse_args(
        ["list", "--after", "0:100,1:50", "--limit", "50"]
    )

    assert args.after == "0:100,1:50"
    assert args.limit == 50


def test_parser_rejects_a_bad_cursor() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["list", "--after", "bad"])


def test_parser_rejects_a_zero_page_size() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["list", "--limit", "0"])


def test_replay_without_a_database_exits_with_a_config_error(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert run(["replay", "--document", str(uuid4())]) == 2
