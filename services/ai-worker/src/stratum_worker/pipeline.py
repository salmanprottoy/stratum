from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Literal, Protocol

from opentelemetry import trace
from opentelemetry.propagate import extract

from .chunker import split
from .errors import PermanentError, PipelineError, TransientError
from .events import DocumentUploaded
from .providers import Embedder, MetadataExtractor
from .repository import Repository

logger = logging.getLogger(__name__)
tracer = trace.get_tracer("stratum-ai-worker")


@dataclass(frozen=True)
class Outcome:
    action: Literal["ack", "retry", "dead_letter"]
    error_code: str | None = None


ACK = Outcome("ack")


class BlobFetcher(Protocol):
    async def get(self, uri: str) -> bytes: ...


class Extractor(Protocol):
    def extract(self, data: bytes, content_type: str, filename: str) -> str: ...


class Metrics(Protocol):
    def observe_processing(self, seconds: float) -> None: ...
    def indexed(self) -> None: ...
    def failed(self, code: str) -> None: ...
    def dlq(self, code: str) -> None: ...


class Pipeline:
    """Turns one document.uploaded.v1 event into indexed chunks."""

    def __init__(
        self,
        repo: Repository,
        blobs: BlobFetcher,
        extractor: Extractor,
        embedder: Embedder,
        metadata: MetadataExtractor,
        chunk_size: int = 1000,
        chunk_overlap: int = 150,
        max_bytes: int = 32 << 20,
        metrics: Metrics | None = None,
    ) -> None:
        self.repo = repo
        self.blobs = blobs
        self.extractor = extractor
        self.embedder = embedder
        self.metadata = metadata
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.max_bytes = max_bytes
        self.metrics = metrics

    async def handle(self, event: DocumentUploaded) -> Outcome:
        # Continue the W3C trace that the API stored on the outbox event.
        parent = extract({"traceparent": event.traceparent}) if event.traceparent else None
        with tracer.start_as_current_span("document.process", context=parent) as span:
            span.set_attribute("document.id", str(event.document_id))
            span.set_attribute("tenant.id", str(event.tenant_id))
            span.set_attribute("event.id", str(event.event_id))
            return await self._handle(event)

    async def _handle(self, event: DocumentUploaded) -> Outcome:
        claim = await self.repo.claim(event.document_id, event.tenant_id)
        if claim.kind == "skip":
            logger.info("document already final", extra={"document_id": str(event.document_id)})
            return ACK
        if claim.kind == "missing":
            return Outcome("dead_letter", "document_not_found")
        if claim.kind == "in_progress":
            return Outcome("retry", "document_busy")

        try:
            data = await self.blobs.get(event.blob_uri)
            if len(data) > self.max_bytes:
                raise PermanentError("document_too_large")
            digest = hashlib.sha256(data).hexdigest()
            if digest != event.content_sha256:
                raise PermanentError("checksum_mismatch")

            text = self.extractor.extract(data, event.content_type, event.filename)
            chunks = split(text, self.chunk_size, self.chunk_overlap)
            if not chunks:
                raise PermanentError("empty_document")
            if len(chunks) > 2000:
                raise PermanentError("document_too_many_chunks")

            embeddings = await self.embedder.embed([c.text for c in chunks])
            if len(embeddings) != len(chunks):
                raise TransientError("embedding_count_mismatch")

            metadata = await self.metadata.extract(text)
            await self.repo.complete(
                event.document_id,
                event.tenant_id,
                [(c.index, c.text, vector) for c, vector in zip(chunks, embeddings, strict=True)],
                metadata.model_dump(),
            )
            if self.metrics:
                self.metrics.indexed()
            logger.info(
                "document indexed",
                extra={
                    "document_id": str(event.document_id),
                    "tenant_id": str(event.tenant_id),
                    "chunks": len(chunks),
                },
            )
            return ACK
        except PipelineError as exc:
            if exc.retryable:
                logger.warning("transient failure", extra={"code": exc.code, "document_id": str(event.document_id)})
                await self._release(event)
                return Outcome("retry", exc.code)
            logger.warning("permanent failure", extra={"code": exc.code, "document_id": str(event.document_id)})
            if self.metrics:
                self.metrics.failed(exc.code)
            await self._mark_failed(event, exc.code)
            return Outcome("dead_letter", exc.code)
        except Exception:
            logger.exception("unexpected pipeline failure", extra={"document_id": str(event.document_id)})
            await self._release(event)
            return Outcome("retry", "internal_error")

    async def _mark_failed(self, event: DocumentUploaded, code: str) -> None:
        try:
            await self.repo.fail(event.document_id, event.tenant_id, code)
        except Exception:
            logger.exception("could not mark document failed", extra={"document_id": str(event.document_id)})

    async def _release(self, event: DocumentUploaded) -> None:
        try:
            await self.repo.release(event.document_id, event.tenant_id)
        except Exception:
            logger.exception(
                "could not release the document claim",
                extra={"document_id": str(event.document_id)},
            )
