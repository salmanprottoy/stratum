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


VALID_METADATA = json.dumps(
    {
        "title": "Invoice",
        "summary": "Total due",
        "language": "en",
        "document_type": "invoice",
        "entities": ["Acme"],
    }
)


def test_embedder_accumulates_usage_across_retry_attempts() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(200, json={"usage": {"total_tokens": 5}})
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"total_tokens": 7},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=2
    )
    vectors, tokens = asyncio.run(embedder.embed_with_usage(["hello"]))

    assert len(vectors) == 1
    assert tokens == 12
    assert calls["count"] == 2


def test_embedder_returns_no_usage_when_an_earlier_attempt_has_unknown_usage() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"total_tokens": 7},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=2
    )
    vectors, tokens = asyncio.run(embedder.embed_with_usage(["hello"]))

    assert len(vectors) == 1
    assert tokens is None


def test_embedder_reports_paid_usage_when_a_retry_fails() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(200, json={"usage": {"total_tokens": 5}})
        return httpx.Response(503, text="down")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=2
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(embedder.embed_with_usage(["hello"]))

    assert err.value.code == "embedding_unavailable"
    assert err.value.usage == 5
    assert err.value.conservative_charge is False


def test_llm_extractor_accumulates_usage_across_invalid_attempts() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        content = "not json" if calls["count"] == 1 else VALID_METADATA
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_retries=2
    )
    metadata, usage = asyncio.run(extractor.extract_with_usage("text"))

    assert metadata.title == "Invoice"
    assert usage == TokenUsage(input_tokens=22, output_tokens=6)


def test_llm_extractor_returns_no_usage_when_an_earlier_attempt_has_unknown_usage() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "not json"}}]}
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": VALID_METADATA}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_retries=2
    )
    metadata, usage = asyncio.run(extractor.extract_with_usage("text"))

    assert metadata.title == "Invoice"
    assert usage is None


def test_llm_extractor_reports_paid_usage_when_a_retry_fails() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "not json"}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 3},
                },
            )
        return httpx.Response(503, text="down")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_retries=2
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(extractor.extract_with_usage("text"))

    assert err.value.code == "llm_unavailable"
    assert err.value.usage == TokenUsage(input_tokens=11, output_tokens=3)
    assert err.value.conservative_charge is False


def metadata_response(usage_json: str) -> bytes:
    return (
        b'{"choices":[{"message":{"content":'
        + json.dumps(VALID_METADATA).encode()
        + b'}}],"usage":'
        + usage_json.encode()
        + b"}"
    )


def test_embedding_usage_rejects_non_finite_tokens() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=(
                b'{"data":[{"index":0,"embedding":[0.1,0.2,0.3]}],'
                b'"usage":{"total_tokens":1e309}}'
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder("http://llm", "key", "model", dim=3, client=client)
    vectors, tokens = asyncio.run(embedder.embed_with_usage(["hello"]))

    assert len(vectors) == 1
    assert tokens is None


@pytest.mark.parametrize(
    "usage",
    [
        '{"prompt_tokens":1e309,"completion_tokens":3}',
        '{"prompt_tokens":11,"completion_tokens":1e309}',
        '{"prompt_tokens":11}',
    ],
)
def test_llm_usage_requires_finite_prompt_and_completion_tokens(usage: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=metadata_response(usage))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor("http://llm", "key", "model", client=client)
    metadata, got = asyncio.run(extractor.extract_with_usage("Acme invoice"))

    assert metadata.title == "Invoice"
    assert got is None


def test_llm_usage_preserves_explicit_zero_completion_tokens() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=metadata_response('{"prompt_tokens":11,"completion_tokens":0}'),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor("http://llm", "key", "model", client=client)
    metadata, usage = asyncio.run(extractor.extract_with_usage("Acme invoice"))

    assert metadata.title == "Invoice"
    assert usage == TokenUsage(input_tokens=11, output_tokens=0)


def test_embedder_treats_read_timeout_as_unknown_billing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=1
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(embedder.embed_with_usage(["hello"]))

    assert err.value.code == "embedding_unavailable"
    assert err.value.conservative_charge is True
    assert err.value.usage is None


def test_embedder_keeps_unknown_usage_after_read_timeout_then_success() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(
            200,
            json={
                "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                "usage": {"total_tokens": 7},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=2
    )
    vectors, tokens = asyncio.run(embedder.embed_with_usage(["hello"]))

    assert len(vectors) == 1
    assert tokens is None
    assert calls["count"] == 2


def test_llm_extractor_treats_read_timeout_as_unknown_billing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_retries=1
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(extractor.extract_with_usage("Acme invoice"))

    assert err.value.code == "llm_unavailable"
    assert err.value.conservative_charge is True
    assert err.value.usage is None


def test_llm_extractor_keeps_unknown_usage_after_read_timeout_then_success() -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(200, content=metadata_response('{"prompt_tokens":11,"completion_tokens":3}'))

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_retries=2
    )
    metadata, usage = asyncio.run(extractor.extract_with_usage("Acme invoice"))

    assert metadata.title == "Invoice"
    assert usage is None
    assert calls["count"] == 2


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


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_embedder_classifies_non_retryable_4xx_as_permanent_without_retrying(
    status: int,
) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(status, text="bad request")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=3
    )
    with pytest.raises(PermanentError) as err:
        asyncio.run(embedder.embed_with_usage(["hello"]))

    assert err.value.code == "embedding_rejected"
    assert calls["count"] == 1


@pytest.mark.parametrize("status", [408, 429])
def test_embedder_retries_408_and_429_as_transient(status: int) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(status, text="retry later")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    embedder = OpenAIEmbedder(
        "http://llm", "key", "model", dim=3, client=client, max_retries=2
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(embedder.embed_with_usage(["hello"]))

    assert err.value.code == "embedding_unavailable"
    assert calls["count"] == 2


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_llm_extractor_classifies_non_retryable_4xx_as_permanent_without_retrying(
    status: int,
) -> None:
    calls = {"count": 0}
    breaker = CircuitBreaker(threshold=1, cooldown_seconds=60, clock=lambda: 0.0)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(status, text="bad request")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm",
        "key",
        "model",
        client=client,
        breaker=breaker,
        max_retries=3,
    )
    with pytest.raises(PermanentError) as err:
        asyncio.run(extractor.extract_with_usage("text"))

    assert err.value.code == "llm_rejected"
    assert calls["count"] == 1
    assert breaker.allow() is True


@pytest.mark.parametrize("status", [408, 429])
def test_llm_extractor_retries_408_and_429_as_transient(status: int) -> None:
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(status, text="retry later")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    extractor = OpenAIMetadataExtractor(
        "http://llm", "key", "model", client=client, max_retries=2
    )
    with pytest.raises(TransientError) as err:
        asyncio.run(extractor.extract_with_usage("text"))

    assert err.value.code == "llm_unavailable"
    assert calls["count"] == 2
