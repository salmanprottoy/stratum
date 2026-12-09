from __future__ import annotations

import asyncio

import pytest

from stratum_worker.errors import PermanentError, TransientError
from stratum_worker.pipeline import Pipeline
from stratum_worker.repository import Claim
from tests.fakes import (
    FakeBlobs,
    FakeEmbedder,
    FakeExtractor,
    FakeMetadata,
    FakeRepo,
    make_event,
)


def build_pipeline(repo: FakeRepo, blobs=None, extractor=None, embedder=None) -> Pipeline:
    return Pipeline(
        repo=repo,
        blobs=blobs or FakeBlobs(b"invoice text"),
        extractor=extractor or FakeExtractor(),
        embedder=embedder or FakeEmbedder(),
        metadata=FakeMetadata(),
        chunk_size=100,
        chunk_overlap=10,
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
