from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

EVENT_TYPE = "document.uploaded.v1"
SCHEMA_VERSION = "1.0"


class InvalidEvent(ValueError):
    """The message is not a valid document.uploaded.v1 envelope."""


class UploadedPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    blob_uri: str = Field(min_length=1, max_length=2048)
    filename: str = Field(min_length=1, max_length=512)
    content_type: str = Field(min_length=1, max_length=255)
    byte_size: int = Field(gt=0)
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class Envelope(BaseModel):
    model_config = ConfigDict(extra="ignore")

    event_id: UUID
    event_type: str
    schema_version: str
    tenant_id: UUID
    correlation_id: str = Field(min_length=1, max_length=128)
    traceparent: str | None = None
    occurred_at: datetime
    payload: dict


@dataclass(frozen=True)
class DocumentUploaded:
    event_id: UUID
    tenant_id: UUID
    correlation_id: str
    traceparent: str | None
    document_id: UUID
    blob_uri: str
    filename: str
    content_type: str
    byte_size: int
    content_sha256: str


def parse_document_uploaded(raw: bytes) -> DocumentUploaded:
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidEvent(f"body is not JSON: {exc}") from exc
    try:
        envelope = Envelope.model_validate(decoded)
        payload = UploadedPayload.model_validate(envelope.payload)
    except ValidationError as exc:
        raise InvalidEvent(str(exc)) from exc
    if envelope.event_type != EVENT_TYPE:
        raise InvalidEvent(f"unexpected event_type {envelope.event_type!r}")
    if envelope.schema_version != SCHEMA_VERSION:
        raise InvalidEvent(f"unsupported schema_version {envelope.schema_version!r}")
    return DocumentUploaded(
        event_id=envelope.event_id,
        tenant_id=envelope.tenant_id,
        correlation_id=envelope.correlation_id,
        traceparent=envelope.traceparent,
        document_id=payload.document_id,
        blob_uri=payload.blob_uri,
        filename=payload.filename,
        content_type=payload.content_type,
        byte_size=payload.byte_size,
        content_sha256=payload.content_sha256,
    )
