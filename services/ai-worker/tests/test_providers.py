from __future__ import annotations

import asyncio
import json
import math

import httpx
import pytest

from stratum_worker.errors import PermanentError, TransientError
from stratum_worker.providers import (
    CircuitBreaker,
    FakeEmbedder,
    FakeMetadataExtractor,
    OpenAIEmbedder,
    OpenAIMetadataExtractor,
)
from stratum_worker.spend import TokenUsage


def test_fake_embedder_is_deterministic_and_normalized() -> None:
    embedder = FakeEmbedder(dim=64)
    first = asyncio.run(embedder.embed(["alpha"]))[0]
    second = asyncio.run(embedder.embed(["alpha"]))[0]
    assert first == second
    assert len(first) == 64
    assert math.isclose(sum(v * v for v in first), 1.0, rel_tol=1e-6)
    other = asyncio.run(embedder.embed(["beta"]))[0]
    assert other != first


def test_fake_metadata_extractor_is_stable() -> None:
    metadata = asyncio.run(FakeMetadataExtractor().extract("Acme Invoice. Total due."))
    assert metadata.title.startswith("Acme Invoice")
    assert "Acme" in metadata.entities
    assert metadata.language == "en"


def test_circuit_breaker_opens_and_recovers() -> None:
    now = [0.0]
    breaker = CircuitBreaker(threshold=2, cooldown_seconds=10, clock=lambda: now[0])
    assert breaker.allow()
    breaker.record_failure()
    assert breaker.allow()
    breaker.record_failure()
    assert not breaker.allow()
    now[0] = 11
    assert breaker.allow()


def test_embedder_reports_token_usage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"prompt_tokens": 5, "total_tokens": 5},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder("http://llm", "key", "model", dim=3, client=client)
    vectors, tokens = asyncio.run(embedder.embed_with_usage(["hello"]))

    assert len(vectors) == 1
    assert tokens == 5


def test_llm_extractor_returns_valid_metadata() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "title": "Invoice",
                                    "summary": "Total due",
                                    "language": "en",
                                    "document_type": "invoice",
                                    "entities": ["Acme"],
                                }
                            )
                        }
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor("http://llm", "key", "model", client=client)
    metadata = asyncio.run(extractor.extract("Acme invoice, total due"))
    assert metadata.document_type == "invoice"
    assert metadata.entities == ["Acme"]


def test_llm_extractor_sends_output_limit_and_reports_usage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["max_tokens"] == 123
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "title": "Invoice",
                                    "summary": "Total due",
                                    "language": "en",
                                    "document_type": "invoice",
                                    "entities": ["Acme"],
                                }
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_output_tokens=123
    )
    metadata, usage = asyncio.run(extractor.extract_with_usage("Acme invoice"))

    assert metadata.title == "Invoice"
    assert usage == TokenUsage(input_tokens=11, output_tokens=3)


def test_llm_extractor_rejects_invalid_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "not json"}}]}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor("http://llm", "key", "model", client=client)

    with pytest.raises(PermanentError) as err:
        asyncio.run(extractor.extract("text"))
    assert err.value.code == "extraction_invalid"


def test_llm_extractor_reports_transient_http_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="down")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor("http://llm", "key", "model", client=client)

    with pytest.raises(TransientError) as err:
        asyncio.run(extractor.extract("text"))
    assert err.value.code == "llm_unavailable"


def test_llm_extractor_respects_an_open_circuit() -> None:
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=60, clock=lambda: 0.0)
    breaker.record_failure()

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("must not call the provider")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, breaker=breaker
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(extractor.extract("text"))
    assert err.value.code == "llm_circuit_open"
