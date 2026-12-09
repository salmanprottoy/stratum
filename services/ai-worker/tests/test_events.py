from __future__ import annotations

import json

import pytest

from stratum_worker.events import InvalidEvent, parse_document_uploaded
from tests.fakes import make_event


def test_parses_a_valid_envelope() -> None:
    event = make_event(b"hello", filename="notes.md", content_type="text/markdown")
    assert event.filename == "notes.md"
    assert event.content_type == "text/markdown"
    assert event.traceparent is not None


def test_rejects_unknown_event_type() -> None:
    raw = json.dumps(
        {
            "event_id": "550e8400-e29b-41d4-a716-446655440000",
            "event_type": "document.deleted.v1",
            "schema_version": "1.0",
            "tenant_id": "2c8d1b5c-7d3e-4d4a-9c52-1a2b3c4d5e6f",
            "correlation_id": "corr-1",
            "occurred_at": "2026-12-09T14:00:00Z",
            "payload": {},
        }
    ).encode()
    with pytest.raises(InvalidEvent):
        parse_document_uploaded(raw)


def test_rejects_missing_payload_field() -> None:
    raw = json.dumps(
        {
            "event_id": "550e8400-e29b-41d4-a716-446655440000",
            "event_type": "document.uploaded.v1",
            "schema_version": "1.0",
            "tenant_id": "2c8d1b5c-7d3e-4d4a-9c52-1a2b3c4d5e6f",
            "correlation_id": "corr-1",
            "occurred_at": "2026-12-09T14:00:00Z",
            "payload": {"document_id": "8a1c3f90-2d1a-4c32-a910-771122334455"},
        }
    ).encode()
    with pytest.raises(InvalidEvent):
        parse_document_uploaded(raw)


def test_rejects_invalid_checksum() -> None:
    with pytest.raises(InvalidEvent):
        make_event(b"hello", content_sha256="not-a-checksum")


def test_rejects_non_json() -> None:
    with pytest.raises(InvalidEvent):
        parse_document_uploaded(b"\x00\x01")
