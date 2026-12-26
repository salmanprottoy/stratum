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


def _validate_against_schema(value: object, schema: dict, path: str = "$") -> None:
    """Validate the subset of JSON Schema draft 2020-12 used by our contracts."""
    import re
    from datetime import datetime
    from uuid import UUID

    if "const" in schema:
        assert value == schema["const"], f"{path}: {value!r} != {schema['const']!r}"

    expected_type = schema.get("type")
    if expected_type == "object":
        assert isinstance(value, dict), f"{path}: expected object, got {type(value).__name__}"
        for req in schema.get("required", []):
            assert req in value, f"{path}: missing required key {req!r}"
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(props)
            assert not extra, f"{path}: unexpected keys {sorted(extra)}"
        for key, prop_schema in props.items():
            if key in value:
                _validate_against_schema(value[key], prop_schema, f"{path}.{key}")
    elif expected_type == "string":
        assert isinstance(value, str), f"{path}: expected string, got {type(value).__name__}"
        if "minLength" in schema:
            assert len(value) >= schema["minLength"], f"{path}: len {len(value)} < {schema['minLength']}"
        if "maxLength" in schema:
            assert len(value) <= schema["maxLength"], f"{path}: len {len(value)} > {schema['maxLength']}"
        if "pattern" in schema:
            assert re.search(schema["pattern"], value), f"{path}: {value!r} does not match {schema['pattern']!r}"
        fmt = schema.get("format")
        if fmt == "uuid":
            UUID(value)
        elif fmt == "date-time":
            datetime.fromisoformat(value.replace("Z", "+00:00"))
    elif expected_type == "integer":
        assert isinstance(value, int) and not isinstance(value, bool), (
            f"{path}: expected integer, got {type(value).__name__}"
        )
        if "minimum" in schema:
            assert value >= schema["minimum"], f"{path}: {value} < {schema['minimum']}"


async def test_requeue_stale_envelope_matches_contract_and_reuses_event_id() -> None:
    import hashlib
    from pathlib import Path
    from uuid import UUID, uuid4

    from stratum_worker.repository import Repository

    schema_path = Path(__file__).resolve().parents[3] / "contracts" / "events" / "document_uploaded.v1.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    tenant_id = uuid4()
    document_id = uuid4()
    row = {
        "id": document_id,
        "tenant_id": tenant_id,
        "filename": "notes.txt",
        "content_type": "text/plain",
        "byte_size": 5,
        "content_sha256": hashlib.sha256(b"hello").hexdigest(),
        "blob_uri": f"az://documents/{tenant_id}/{document_id}/notes.txt",
    }

    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

    class FakeConn:
        def __init__(self) -> None:
            self.inserts: list[tuple[str, tuple]] = []

        def transaction(self) -> FakeTx:
            return FakeTx()

        async def fetch(self, _sql: str, *_args):
            return [row]

        async def execute(self, sql: str, *args):
            if "INSERT INTO outbox_events" in sql:
                self.inserts.append((sql, args))

    class FakeAcquire:
        def __init__(self, conn: FakeConn) -> None:
            self._conn = conn

        async def __aenter__(self) -> FakeConn:
            return self._conn

        async def __aexit__(self, *_):
            return None

    class FakePool:
        def __init__(self, conn: FakeConn) -> None:
            self._conn = conn

        def acquire(self) -> FakeAcquire:
            return FakeAcquire(self._conn)

    conn = FakeConn()
    repo = Repository(FakePool(conn), lease_seconds=600)  # type: ignore[arg-type]

    assert await repo.requeue_stale(limit=10) == 1
    assert len(conn.inserts) == 1
    sql, args = conn.inserts[0]
    assert "(id," in sql.replace(" ", "").lower() or "(id,tenant_id" in sql.replace(" ", "").replace("\n", "").lower()
    event_id_arg = args[0]
    event = json.loads(args[-1])
    assert "traceparent" not in event
    assert event_id_arg == UUID(event["event_id"])
    _validate_against_schema(event, schema)
    parsed = parse_document_uploaded(json.dumps(event).encode())
    assert parsed.event_id == UUID(event["event_id"])
    assert parsed.traceparent is None
