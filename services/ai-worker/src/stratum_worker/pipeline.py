from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Literal, Protocol, TypeVar
from uuid import UUID

from opentelemetry import trace
from opentelemetry.propagate import extract

from .chunker import split
from .errors import PermanentError, PipelineError, TransientError
from .events import DocumentUploaded
from .providers import (
    EXTRACT_SYSTEM_PROMPT,
    MAX_EXTRACT_CHARS,
    Embedder,
    Metadata,
    MetadataExtractor,
)
from .repository import Repository
from .spend import (
    AI_SPEND_CAP_EXCEEDED,
    Pricing,
    TokenUsage,
    cost_micros,
    month_start,
)

logger = logging.getLogger(__name__)
tracer = trace.get_tracer("stratum-ai-worker")


@dataclass(frozen=True)
class Outcome:
    action: Literal["ack", "retry", "dead_letter"]
    error_code: str | None = None
    claim_token: UUID | None = None


ACK = Outcome("ack")

T = TypeVar("T")
U = TypeVar("U")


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
        pricing: Pricing | None = None,
        clock: Callable[[], datetime] | None = None,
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
        self.pricing = pricing or Pricing()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    async def handle(
        self, event: DocumentUploaded, *, final_attempt: bool = False
    ) -> Outcome:
        # Continue the W3C trace that the API stored on the outbox event.
        parent = extract({"traceparent": event.traceparent}) if event.traceparent else None
        with tracer.start_as_current_span("document.process", context=parent) as span:
            span.set_attribute("document.id", str(event.document_id))
            span.set_attribute("tenant.id", str(event.tenant_id))
            span.set_attribute("event.id", str(event.event_id))
            return await self._handle(event, final_attempt=final_attempt)

    async def _handle(
        self, event: DocumentUploaded, *, final_attempt: bool = False
    ) -> Outcome:
        claim = await self.repo.claim(event.document_id, event.tenant_id)
        if claim.kind == "skip":
            logger.info("document already final", extra={"document_id": str(event.document_id)})
            return ACK
        if claim.kind == "missing":
            return Outcome("dead_letter", "document_not_found")
        if claim.kind == "in_progress":
            return Outcome("retry", "document_busy")
        if claim.token is None:
            raise RuntimeError("claimed document missing claim token")
        claim_token = claim.token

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

            embeddings = await self._embed(event, [c.text for c in chunks])
            if len(embeddings) != len(chunks):
                raise TransientError("embedding_count_mismatch")

            metadata = await self._extract_metadata(event, text)
            completed = await self.repo.complete(
                event.document_id,
                event.tenant_id,
                [(c.index, c.text, vector) for c, vector in zip(chunks, embeddings, strict=True)],
                metadata.model_dump(),
                claim_token,
            )
            if not completed:
                logger.warning(
                    "claim lost before completion; ignoring stale write",
                    extra={
                        "document_id": str(event.document_id),
                        "tenant_id": str(event.tenant_id),
                    },
                )
                return ACK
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
                if final_attempt:
                    return await self._fail_final(event, exc.code, claim_token)
                logger.warning("transient failure", extra={"code": exc.code, "document_id": str(event.document_id)})
                released = await self._release(event, claim_token)
                if not released:
                    return ACK
                return Outcome("retry", exc.code, claim_token=claim_token)
            logger.warning("permanent failure", extra={"code": exc.code, "document_id": str(event.document_id)})
            if exc.code != "document_not_found":
                failed = await self._mark_failed(event, exc.code, claim_token)
                if not failed:
                    return ACK
            if self.metrics:
                self.metrics.failed(exc.code)
            return Outcome("dead_letter", exc.code)
        except Exception:
            logger.exception("unexpected pipeline failure", extra={"document_id": str(event.document_id)})
            if final_attempt:
                return await self._fail_final(event, "internal_error", claim_token)
            released = await self._release(event, claim_token)
            if not released:
                return ACK
            return Outcome("retry", "internal_error", claim_token=claim_token)

    async def _fail_final(
        self, event: DocumentUploaded, code: str, claim_token: UUID
    ) -> Outcome:
        failed = await self._mark_failed(event, code, claim_token)
        if not failed:
            return ACK
        if self.metrics:
            self.metrics.failed(code)
        return Outcome("dead_letter", code)

    async def _reserve(
        self, event: DocumentUploaded, amount_micros: int
    ) -> tuple[date, int] | None:
        if amount_micros <= 0:
            return None
        period_start = month_start(self.clock())
        allowed = await self.repo.reserve_ai_spend(
            event.tenant_id,
            period_start,
            amount_micros,
            self.pricing.monthly_budget_micros,
        )
        if not allowed:
            raise PermanentError(AI_SPEND_CAP_EXCEEDED)
        return period_start, amount_micros

    async def _settle(
        self,
        event: DocumentUploaded,
        reservation: tuple[date, int] | None,
        actual_micros: int,
    ) -> None:
        if reservation is None:
            return
        period_start, reserved = reservation
        await self.repo.settle_ai_spend(
            event.tenant_id, period_start, reserved, actual_micros
        )

    async def _release_spend(
        self, event: DocumentUploaded, reservation: tuple[date, int] | None
    ) -> None:
        try:
            await self._settle(event, reservation, 0)
        except Exception:
            logger.exception(
                "could not release ai spend reservation",
                extra={"document_id": str(event.document_id)},
            )

    async def _spend_call(
        self,
        event: DocumentUploaded,
        reserved: int,
        call: Callable[[], Awaitable[tuple[T, U | None]]],
        usage_cost: Callable[[U], int],
    ) -> T:
        reservation = await self._reserve(event, reserved)
        try:
            result, usage = await call()
        except PermanentError:
            # The reservation is already charged. A permanent error may follow
            # a billed provider response, so keep the full estimate.
            raise
        except TransientError as exc:
            await self._settle_failed_call(event, reservation, exc, usage_cost)
            raise
        except Exception:
            # An unexpected provider failure does not prove that no request
            # was billed. Keep the reservation unless the adapter classifies
            # the failure as a TransientError with known usage or no usage.
            raise
        actual = reserved if usage is None else min(usage_cost(usage), reserved)
        await self._settle(event, reservation, actual)
        return result

    async def _settle_failed_call(
        self,
        event: DocumentUploaded,
        reservation: tuple[date, int] | None,
        error: PipelineError,
        usage_cost: Callable[[Any], int],
    ) -> None:
        if reservation is None:
            return
        if error.conservative_charge:
            # Paid attempts with unknown usage keep the full conservative
            # reservation charged.
            return
        if error.usage is None:
            await self._release_spend(event, reservation)
            return
        period_start, reserved = reservation
        try:
            actual = min(usage_cost(error.usage), reserved)
            if actual != reserved:
                await self.repo.settle_ai_spend(
                    event.tenant_id, period_start, reserved, actual
                )
        except Exception:
            logger.exception(
                "could not settle ai spend after provider failure",
                extra={"document_id": str(event.document_id)},
            )

    async def _embed(self, event: DocumentUploaded, texts: list[str]) -> list[list[float]]:
        price = self.pricing.embedding_micros_per_million
        if price <= 0:
            return await self.embedder.embed(texts)
        estimated_tokens = max(1, sum(len(text.encode("utf-8")) for text in texts))
        retries = max(1, int(getattr(self.embedder, "max_retries", 3)))
        reserved = cost_micros(estimated_tokens * retries, price)

        async def call() -> tuple[list[list[float]], int | None]:
            if hasattr(self.embedder, "embed_with_usage"):
                return await self.embedder.embed_with_usage(texts)
            return await self.embedder.embed(texts), None

        return await self._spend_call(
            event,
            reserved,
            call,
            lambda tokens: cost_micros(int(tokens), price),
        )

    async def _extract_metadata(self, event: DocumentUploaded, text: str) -> Metadata:
        input_price = self.pricing.llm_input_micros_per_million
        output_price = self.pricing.llm_output_micros_per_million
        if input_price <= 0 and output_price <= 0:
            return await self.metadata.extract(text)
        input_tokens = max(
            1,
            len((EXTRACT_SYSTEM_PROMPT + text[:MAX_EXTRACT_CHARS]).encode("utf-8")),
        )
        output_tokens = self.pricing.llm_max_output_tokens
        retries = max(1, int(getattr(self.metadata, "max_retries", 3)))
        reserved = retries * (
            cost_micros(input_tokens, input_price)
            + cost_micros(output_tokens, output_price)
        )

        async def call() -> tuple[Metadata, TokenUsage | None]:
            if hasattr(self.metadata, "extract_with_usage"):
                return await self.metadata.extract_with_usage(text)
            return await self.metadata.extract(text), None

        return await self._spend_call(
            event,
            reserved,
            call,
            lambda usage: (
                cost_micros(usage.input_tokens, input_price)
                + cost_micros(usage.output_tokens, output_price)
            ),
        )

    async def _mark_failed(
        self, event: DocumentUploaded, code: str, claim_token: UUID
    ) -> bool:
        try:
            failed = await self.repo.fail(
                event.document_id, event.tenant_id, code, claim_token
            )
            if not failed:
                logger.warning(
                    "claim lost before failing document; ignoring stale write",
                    extra={"document_id": str(event.document_id), "code": code},
                )
            return failed
        except Exception:
            logger.exception("could not mark document failed", extra={"document_id": str(event.document_id)})
            return True

    async def _release(self, event: DocumentUploaded, claim_token: UUID) -> bool:
        try:
            released = await self.repo.release(
                event.document_id, event.tenant_id, claim_token
            )
            if not released:
                logger.warning(
                    "claim lost before releasing document; ignoring stale write",
                    extra={"document_id": str(event.document_id)},
                )
            return released
        except Exception:
            logger.exception(
                "could not release the document claim",
                extra={"document_id": str(event.document_id)},
            )
            return True
