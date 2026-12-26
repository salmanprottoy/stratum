from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone

import pytest

from stratum_worker.errors import PermanentError, TransientError
from stratum_worker.pipeline import Pipeline
from stratum_worker.providers import Metadata
from stratum_worker.repository import Claim
from stratum_worker.spend import Pricing, TokenUsage
from tests.fakes import (
    FakeBlobs,
    FakeEmbedder,
    FakeExtractor,
    FakeMetadata,
    FakeRepo,
    make_event,
)


def build_pipeline(
    repo: FakeRepo,
    blobs=None,
    extractor=None,
    embedder=None,
    metadata=None,
    pricing: Pricing | None = None,
    clock=None,
) -> Pipeline:
    return Pipeline(
        repo=repo,
        blobs=blobs or FakeBlobs(b"invoice text"),
        extractor=extractor or FakeExtractor(),
        embedder=embedder or FakeEmbedder(),
        metadata=metadata or FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        pricing=pricing,
        clock=clock,
    )


def test_happy_path_indexes_chunks() -> None:
    repo = FakeRepo()
    pipeline = build_pipeline(repo)
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "ack"
    assert len(repo.completed) == 1
    _, _, chunks, metadata = repo.completed[0]
    assert len(chunks) == 1
    assert chunks[0][1] == "The invoice total is forty two."
    assert metadata["title"] == "Invoice"
    assert repo.failed == []


def test_duplicate_delivery_is_acknowledged_without_work() -> None:
    repo = FakeRepo(claim=Claim("skip", "INDEXED"))
    pipeline = build_pipeline(repo)
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "ack"
    assert repo.completed == []


def test_missing_document_is_dead_lettered() -> None:
    repo = FakeRepo(claim=Claim("missing"))
    pipeline = build_pipeline(repo)
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "document_not_found"
    assert repo.failed == []


def test_in_progress_document_is_retried() -> None:
    repo = FakeRepo(claim=Claim("in_progress", "PROCESSING"))
    pipeline = build_pipeline(repo)
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "retry"
    assert outcome.error_code == "document_busy"
    assert repo.released == []


def test_checksum_mismatch_fails_the_document() -> None:
    repo = FakeRepo()
    pipeline = build_pipeline(repo)
    event = make_event(b"invoice text", content_sha256="0" * 64)
    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "checksum_mismatch"
    assert repo.failed == ["checksum_mismatch"]


def test_permanent_extraction_error_fails_the_document() -> None:
    repo = FakeRepo()
    pipeline = build_pipeline(
        repo, extractor=FakeExtractor(PermanentError("pdf_parse_failed"))
    )
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "pdf_parse_failed"
    assert repo.failed == ["pdf_parse_failed"]
    assert repo.released == []


def test_transient_blob_error_retries_without_marking_failed() -> None:
    repo = FakeRepo()
    pipeline = build_pipeline(
        repo, blobs=FakeBlobs(TransientError("blob_unavailable"))
    )
    event = make_event(b"invoice text")
    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "blob_unavailable"
    assert repo.failed == []
    assert repo.released == [(event.document_id, event.tenant_id)]


def test_embedding_count_mismatch_retries() -> None:
    repo = FakeRepo()
    pipeline = build_pipeline(repo, embedder=FakeEmbedder(vectors=[]))
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "retry"
    assert outcome.error_code == "embedding_count_mismatch"


def test_unexpected_error_retries() -> None:
    repo = FakeRepo()
    pipeline = build_pipeline(repo, blobs=FakeBlobs(RuntimeError("boom")))
    event = make_event(b"invoice text")
    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "internal_error"
    assert repo.released == [(event.document_id, event.tenant_id)]


class CountingEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return [[0.01] * 8 for _ in texts]


class CountingMetadata:
    def __init__(self) -> None:
        self.calls = 0

    async def extract(self, text: str) -> Metadata:
        self.calls += 1
        return Metadata(title="Invoice")


class UsageEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:  # pragma: no cover
        raise AssertionError("embed_with_usage must be used")

    async def embed_with_usage(self, texts: list[str]):
        return [[0.01] * 8 for _ in texts], 4


class UsageMetadata:
    async def extract(self, text: str) -> Metadata:  # pragma: no cover
        raise AssertionError("extract_with_usage must be used")

    async def extract_with_usage(self, text: str):
        return Metadata(title="Invoice"), TokenUsage(input_tokens=7, output_tokens=3)


class FailingEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise TransientError("embedding_unavailable")


class PermanentFailingEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise PermanentError("embedding_dimension_mismatch")


class UsageFailingEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise TransientError("embedding_unavailable", usage=4)


class ConservativeFailingEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise TransientError("embedding_unavailable", conservative_charge=True)


class UnexpectedEmbedder:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("boom")


class UnexpectedMetadata:
    async def extract(self, text: str) -> Metadata:
        raise RuntimeError("boom")


class FailingSettleRepo(FakeRepo):
    async def settle_ai_spend(self, tenant_id, period_start, reserved_micros, actual_micros):
        raise AssertionError("permanent failure must not settle")


def test_ai_spend_cap_fails_document_without_calling_providers() -> None:
    repo = FakeRepo()
    embedder = CountingEmbedder()
    metadata = CountingMetadata()
    pipeline = build_pipeline(
        repo,
        embedder=embedder,
        metadata=metadata,
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            llm_input_micros_per_million=1_000_000,
            llm_output_micros_per_million=1_000_000,
            monthly_budget_micros=0,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "ai_spend_cap_exceeded"
    assert repo.failed == ["ai_spend_cap_exceeded"]
    assert embedder.calls == 0
    assert metadata.calls == 0


def test_ai_spend_settles_reservations_to_actual_usage() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=UsageEmbedder(),
        metadata=UsageMetadata(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            llm_input_micros_per_million=1_000_000,
            llm_output_micros_per_million=2_000_000,
            monthly_budget_micros=1_000,
            llm_max_output_tokens=100,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "ack"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == 17
    assert len(repo.ai_reservations) == 2
    assert sum(repo.ai_reservations) > 17


def test_ai_spend_releases_the_reservation_when_the_provider_fails() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=FailingEmbedder(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            monthly_budget_micros=1_000,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "embedding_unavailable"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend.get(key, 0) == 0
    assert len(repo.ai_reservations) == 1


def test_ai_spend_keeps_the_reservation_on_a_permanent_provider_error() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=PermanentFailingEmbedder(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            monthly_budget_micros=1_000,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "embedding_dimension_mismatch"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == repo.ai_reservations[0] > 0


def test_ai_spend_keeps_the_reservation_without_settling_on_a_permanent_provider_error() -> None:
    repo = FailingSettleRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=PermanentFailingEmbedder(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            monthly_budget_micros=1_000,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "embedding_dimension_mismatch"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == repo.ai_reservations[0] > 0


def test_ai_spend_settles_partial_usage_after_a_transient_provider_error() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=UsageFailingEmbedder(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            monthly_budget_micros=1_000,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "embedding_unavailable"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == 4


def test_ai_spend_keeps_the_reservation_after_a_transient_error_with_unknown_paid_usage() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=ConservativeFailingEmbedder(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            monthly_budget_micros=1_000,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "embedding_unavailable"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == repo.ai_reservations[0] > 0


def test_ai_spend_keeps_reservation_on_unexpected_embedding_exception() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        embedder=UnexpectedEmbedder(),
        pricing=Pricing(
            embedding_micros_per_million=1_000_000,
            monthly_budget_micros=1_000_000,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "internal_error"
    assert repo.released == [(event.document_id, event.tenant_id)]
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == repo.ai_reservations[0] > 0


def test_ai_spend_keeps_reservation_on_unexpected_metadata_exception() -> None:
    repo = FakeRepo()
    event = make_event(b"invoice text")
    pipeline = build_pipeline(
        repo,
        metadata=UnexpectedMetadata(),
        pricing=Pricing(
            llm_input_micros_per_million=1_000_000,
            llm_output_micros_per_million=1_000_000,
            monthly_budget_micros=1_000_000,
            llm_max_output_tokens=100,
        ),
        clock=lambda: datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
    )

    outcome = asyncio.run(pipeline.handle(event))

    assert outcome.action == "retry"
    assert outcome.error_code == "internal_error"
    key = (event.tenant_id, date(2026, 12, 1))
    assert repo.ai_spend[key] == repo.ai_reservations[0] > 0


@pytest.mark.parametrize("size", [1, 50, 500])
def test_chunk_count_scales_with_document(size: int) -> None:
    repo = FakeRepo()
    text = ("Sentence about invoices. " * size).strip()
    pipeline = build_pipeline(
        repo, blobs=FakeBlobs(text.encode()), extractor=FakeExtractor(text)
    )
    outcome = asyncio.run(pipeline.handle(make_event(text.encode())))

    assert outcome.action == "ack"
    chunks = repo.completed[0][2]
    assert len(chunks) >= 1
    assert len(chunks) >= len(text) // 100
    assert all(len(chunk[1]) <= 100 for chunk in chunks)


class RecordingMetrics:
    def __init__(self) -> None:
        self.indexed_count = 0
        self.failed_codes: list[str] = []
        self.dlq_codes: list[str] = []

    def observe_processing(self, seconds: float) -> None:
        pass

    def indexed(self) -> None:
        self.indexed_count += 1

    def failed(self, code: str) -> None:
        self.failed_codes.append(code)

    def dlq(self, code: str) -> None:
        self.dlq_codes.append(code)


def test_happy_path_passes_claim_token_to_complete() -> None:
    repo = FakeRepo()
    metrics = RecordingMetrics()
    pipeline = Pipeline(
        repo=repo,
        blobs=FakeBlobs(b"invoice text"),
        extractor=FakeExtractor(),
        embedder=FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        metrics=metrics,
    )
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "ack"
    assert repo.completed_tokens == [repo.claim_result.token]
    assert metrics.indexed_count == 1


def test_lost_claim_on_complete_acks_without_indexing_metric() -> None:
    repo = FakeRepo(complete_ok=False)
    metrics = RecordingMetrics()
    pipeline = Pipeline(
        repo=repo,
        blobs=FakeBlobs(b"invoice text"),
        extractor=FakeExtractor(),
        embedder=FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        metrics=metrics,
    )
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "ack"
    assert repo.completed_tokens == [repo.claim_result.token]
    assert repo.completed == []
    assert metrics.indexed_count == 0


def test_lost_claim_on_permanent_error_acks_without_dead_letter_or_failed_metric() -> None:
    repo = FakeRepo(fail_ok=False)
    metrics = RecordingMetrics()
    pipeline = Pipeline(
        repo=repo,
        blobs=FakeBlobs(b"invoice text"),
        extractor=FakeExtractor(PermanentError("pdf_parse_failed")),
        embedder=FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        metrics=metrics,
    )
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "ack"
    assert repo.failed_tokens == [repo.claim_result.token]
    assert repo.failed == []
    assert metrics.failed_codes == []


def test_lost_claim_on_transient_release_acks_without_retry() -> None:
    repo = FakeRepo(release_ok=False)
    pipeline = build_pipeline(
        repo, blobs=FakeBlobs(TransientError("blob_unavailable"))
    )
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "ack"
    assert repo.released_tokens == [repo.claim_result.token]
    assert repo.released == []


def test_final_attempt_transient_error_fails_fenced_without_releasing() -> None:
    repo = FakeRepo()
    metrics = RecordingMetrics()
    pipeline = Pipeline(
        repo=repo,
        blobs=FakeBlobs(TransientError("blob_unavailable")),
        extractor=FakeExtractor(),
        embedder=FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        metrics=metrics,
    )
    outcome = asyncio.run(
        pipeline.handle(make_event(b"invoice text"), final_attempt=True)
    )

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "blob_unavailable"
    assert repo.failed == ["blob_unavailable"]
    assert repo.failed_tokens == [repo.claim_result.token]
    assert repo.released == []
    assert metrics.failed_codes == ["blob_unavailable"]


def test_final_attempt_lost_claim_acks_without_dead_letter() -> None:
    repo = FakeRepo(fail_ok=False)
    metrics = RecordingMetrics()
    pipeline = Pipeline(
        repo=repo,
        blobs=FakeBlobs(TransientError("blob_unavailable")),
        extractor=FakeExtractor(),
        embedder=FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        metrics=metrics,
    )
    outcome = asyncio.run(
        pipeline.handle(make_event(b"invoice text"), final_attempt=True)
    )

    assert outcome.action == "ack"
    assert repo.failed_tokens == [repo.claim_result.token]
    assert repo.failed == []
    assert metrics.failed_codes == []


def test_final_attempt_in_progress_still_returns_document_busy() -> None:
    repo = FakeRepo(claim=Claim("in_progress", "PROCESSING"))
    pipeline = build_pipeline(repo)
    outcome = asyncio.run(
        pipeline.handle(make_event(b"invoice text"), final_attempt=True)
    )

    assert outcome.action == "retry"
    assert outcome.error_code == "document_busy"
    assert repo.failed == []


def test_document_deleted_before_complete_dead_letters_without_failing_row() -> None:
    class DeletedOnCompleteRepo(FakeRepo):
        async def complete(self, document_id, tenant_id, chunks, metadata, claim_token):
            raise PermanentError("document_not_found")

    repo = DeletedOnCompleteRepo(fail_ok=False)
    metrics = RecordingMetrics()
    pipeline = Pipeline(
        repo=repo,
        blobs=FakeBlobs(b"invoice text"),
        extractor=FakeExtractor(),
        embedder=FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
        metrics=metrics,
    )
    outcome = asyncio.run(pipeline.handle(make_event(b"invoice text")))

    assert outcome.action == "dead_letter"
    assert outcome.error_code == "document_not_found"
    assert repo.failed_tokens == []
    assert metrics.failed_codes == ["document_not_found"]
