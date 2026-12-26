from __future__ import annotations

import hashlib
import json
from uuid import uuid4

from stratum_worker.events import DocumentUploaded, parse_document_uploaded
from stratum_worker.repository import Claim


def make_event(data: bytes, tenant_id=None, **payload_overrides) -> DocumentUploaded:
    payload = {
        "document_id": str(uuid4()),
        "blob_uri": "az://documents/tenant/doc.txt",
        "filename": "doc.txt",
        "content_type": "text/plain",
        "byte_size": max(1, len(data)),
        "content_sha256": hashlib.sha256(data).hexdigest(),
    }
    payload.update(payload_overrides)
    envelope = {
        "event_id": str(uuid4()),
        "event_type": "document.uploaded.v1",
        "schema_version": "1.0",
        "tenant_id": str(tenant_id or uuid4()),
        "correlation_id": "corr-1",
        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
        "occurred_at": "2026-12-09T14:00:00Z",
        "payload": payload,
    }
    return parse_document_uploaded(json.dumps(envelope).encode())


class FakeRepo:
    def __init__(
        self,
        claim: Claim | None = None,
        *,
        complete_ok: bool = True,
        fail_ok: bool = True,
        release_ok: bool = True,
    ) -> None:
        self.claim_result = claim or Claim("claimed", "PROCESSING", token=uuid4())
        self.claim_calls = 0
        self.complete_ok = complete_ok
        self.fail_ok = fail_ok
        self.release_ok = release_ok
        self.completed: list[tuple] = []
        self.completed_tokens: list = []
        self.failed: list[str] = []
        self.failed_tokens: list = []
        self.released: list[tuple] = []
        self.released_tokens: list = []
        self.ai_spend: dict[tuple, int] = {}
        self.ai_reservations: list[int] = []

    async def claim(self, document_id, tenant_id):
        self.claim_calls += 1
        return self.claim_result

    async def complete(self, document_id, tenant_id, chunks, metadata, claim_token):
        self.completed_tokens.append(claim_token)
        if not self.complete_ok:
            return False
        self.completed.append((document_id, tenant_id, chunks, metadata))
        return True

    async def release(self, document_id, tenant_id, claim_token):
        self.released_tokens.append(claim_token)
        if not self.release_ok:
            return False
        self.released.append((document_id, tenant_id))
        return True

    async def fail(self, document_id, tenant_id, error_code, claim_token):
        self.failed_tokens.append(claim_token)
        if not self.fail_ok:
            return False
        self.failed.append(error_code)
        return True

    async def reserve_ai_spend(self, tenant_id, period_start, amount_micros, cap_micros):
        if amount_micros < 0 or cap_micros < 0:
            raise ValueError("spend amounts must be non-negative")
        if amount_micros == 0:
            return True
        key = (tenant_id, period_start)
        current = self.ai_spend.get(key, 0)
        if current + amount_micros > cap_micros:
            return False
        self.ai_spend[key] = current + amount_micros
        self.ai_reservations.append(amount_micros)
        return True

    async def settle_ai_spend(self, tenant_id, period_start, reserved_micros, actual_micros):
        if reserved_micros < 0 or actual_micros < 0:
            raise ValueError("spend amounts must be non-negative")
        key = (tenant_id, period_start)
        current = self.ai_spend.get(key, 0)
        self.ai_spend[key] = max(current - reserved_micros, 0) + actual_micros


class FakeBlobs:
    def __init__(self, data: bytes | Exception) -> None:
        self.data = data

    async def get(self, uri: str) -> bytes:
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class FakeExtractor:
    def __init__(self, text: str | Exception = "The invoice total is forty two.") -> None:
        self.text = text

    def extract(self, data: bytes, content_type: str, filename: str) -> str:
        if isinstance(self.text, Exception):
            raise self.text
        return self.text


class FakeEmbedder:
    def __init__(self, vectors: list[list[float]] | Exception | None = None) -> None:
        self.vectors = vectors

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if isinstance(self.vectors, Exception):
            raise self.vectors
        if self.vectors is not None:
            return self.vectors
        return [[0.01] * 8 for _ in texts]


class FakeMetadata:
    async def extract(self, text: str):
        from stratum_worker.providers import Metadata

        return Metadata(title="Invoice", summary="A test invoice", entities=["Invoice"])


class FakePipeline:
    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.final_attempts: list[bool] = []

    async def handle(self, event, *, final_attempt: bool = False):
        self.final_attempts.append(final_attempt)
        return self.outcome


class FakeDelivery:
    def __init__(self, event, attempt: int = 1) -> None:
        self.event = event
        self.attempt = attempt
        self.acked = False
        self.retried: tuple[int, float] | None = None
        self.rescheduled: float | None = None
        self.dead: str | None = None

    async def ack(self) -> None:
        self.acked = True

    async def retry(self, next_attempt: int, delay: float) -> None:
        self.retried = (next_attempt, delay)

    async def reschedule(self, delay: float) -> None:
        self.rescheduled = delay

    async def dead_letter(self, code: str) -> None:
        self.dead = code
