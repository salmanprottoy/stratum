from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from collections.abc import Callable
from typing import Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

from .errors import PermanentError, PipelineError, TransientError
from .spend import TokenUsage

EXTRACT_SYSTEM_PROMPT = (
    "Extract JSON with keys title, summary, language, "
    "document_type, entities (array of strings)."
)
MAX_EXTRACT_CHARS = 12000


def _token_count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0:
        return None
    try:
        return int(value)
    except (OverflowError, ValueError):
        return None


def _is_permanent_http_status(exc: httpx.HTTPError) -> bool:
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    status = exc.response.status_code
    return 400 <= status < 500 and status not in {408, 429}


def _request_may_have_billed(exc: httpx.HTTPError) -> bool:
    if isinstance(
        exc,
        (
            httpx.HTTPStatusError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.PoolTimeout,
            httpx.LocalProtocolError,
            httpx.UnsupportedProtocol,
        ),
    ):
        return False
    return True


def _embedding_tokens(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    tokens = usage.get("total_tokens")
    if tokens is None or tokens == 0:
        tokens = usage.get("prompt_tokens")
    return _token_count(tokens)


def _completion_usage(payload: object) -> TokenUsage | None:
    if not isinstance(payload, dict):
        return None
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    if "prompt_tokens" not in usage or "completion_tokens" not in usage:
        return None
    prompt = _token_count(usage.get("prompt_tokens"))
    completion = _token_count(usage.get("completion_tokens"))
    if prompt is None or completion is None:
        return None
    return TokenUsage(input_tokens=prompt, output_tokens=completion)


def _attach_usage(
    error: PipelineError,
    paid_unknown: bool,
    saw_usage: bool,
    usage: object,
) -> None:
    if paid_unknown:
        error.conservative_charge = True
    elif saw_usage:
        error.usage = usage


class Metadata(BaseModel):
    title: str = ""
    summary: str = ""
    language: str = "unknown"
    document_type: str = "unknown"
    entities: list[str] = Field(default_factory=list)


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class MetadataExtractor(Protocol):
    async def extract(self, text: str) -> Metadata: ...


class FakeEmbedder:
    """Deterministic vectors, identical to the Go fake embedder.

    Both services must agree so local hybrid search is meaningful.
    """

    def __init__(self, dim: int = 1536) -> None:
        self.dim = dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        seed = hashlib.sha256(text.encode("utf-8")).digest()
        values = [
            math.sin((seed[i % 32] + 1) * 0.017 + i * 0.731)
            for i in range(self.dim)
        ]
        norm = math.sqrt(sum(v * v for v in values))
        if norm == 0:
            values[0] = 1.0
            return values
        return [v / norm for v in values]


class OpenAIEmbedder:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        dim: int = 1536,
        client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self._client = client
        self.max_retries = max(1, max_retries)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors, _ = await self.embed_with_usage(texts)
        return vectors

    async def embed_with_usage(
        self, texts: list[str]
    ) -> tuple[list[list[float]], int | None]:
        if not texts:
            return [], None
        client = self._client or httpx.AsyncClient(timeout=30.0)
        last: Exception | None = None
        billed_tokens = 0
        saw_usage = False
        paid_unknown = False
        try:
            for attempt in range(self.max_retries):
                if attempt:
                    await asyncio.sleep(attempt * 0.25)
                try:
                    response = await client.post(
                        f"{self.base_url}/embeddings",
                        headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                        json={"model": self.model, "input": texts},
                    )
                    response.raise_for_status()
                except httpx.HTTPError as exc:
                    if _is_permanent_http_status(exc):
                        raise PermanentError("embedding_rejected", str(exc)) from exc
                    if _request_may_have_billed(exc):
                        paid_unknown = True
                    last = exc
                    continue
                try:
                    payload = response.json()
                except ValueError as exc:
                    paid_unknown = True
                    last = exc
                    continue
                tokens = _embedding_tokens(payload)
                if tokens is None:
                    paid_unknown = True
                else:
                    billed_tokens += tokens
                    saw_usage = True
                try:
                    data = payload["data"]
                    vectors = [
                        item["embedding"]
                        for item in sorted(data, key=lambda d: d["index"])
                    ]
                    if len(vectors) != len(texts):
                        error = TransientError("embedding_count_mismatch")
                        _attach_usage(error, paid_unknown, saw_usage, billed_tokens)
                        raise error
                    if any(len(v) != self.dim for v in vectors):
                        raise PermanentError("embedding_dimension_mismatch")
                except (KeyError, TypeError, ValueError) as exc:
                    last = exc
                    continue
                if paid_unknown:
                    return vectors, None
                return vectors, (billed_tokens if saw_usage else None)
            error = TransientError("embedding_unavailable", str(last))
            _attach_usage(error, paid_unknown, saw_usage, billed_tokens)
            raise error
        finally:
            if self._client is None:
                await client.aclose()


class CircuitBreaker:
    """Opens after `threshold` consecutive failures and cools down."""

    def __init__(
        self,
        threshold: int = 5,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    def allow(self) -> bool:
        if self._opened_at is None:
            return True
        if self._clock() - self._opened_at >= self.cooldown_seconds:
            self._opened_at = None
            self._failures = 0
            return True
        return False

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.threshold:
            self._opened_at = self._clock()


class FakeMetadataExtractor:
    """Deterministic extraction used for local runs and tests."""

    _ENTITY = re.compile(r"\b[A-Z][a-z]{2,}\b")

    async def extract(self, text: str) -> Metadata:
        first_line = text.strip().splitlines()[0] if text.strip() else ""
        entities = sorted({m.group(0) for m in self._ENTITY.finditer(text)})[:10]
        return Metadata(
            title=first_line[:120],
            summary=" ".join(text.split())[:240],
            language="en",
            document_type="unknown",
            entities=entities,
        )


class OpenAIMetadataExtractor:
    """Structured extraction through an OpenAI-compatible chat endpoint."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        client: httpx.AsyncClient | None = None,
        breaker: CircuitBreaker | None = None,
        max_retries: int = 3,
        max_output_tokens: int = 500,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self._client = client
        self.breaker = breaker or CircuitBreaker()
        self.max_retries = max(1, max_retries)
        self.max_output_tokens = max(1, max_output_tokens)

    async def extract(self, text: str) -> Metadata:
        metadata, _ = await self.extract_with_usage(text)
        return metadata

    async def extract_with_usage(
        self, text: str
    ) -> tuple[Metadata, TokenUsage | None]:
        if not self.breaker.allow():
            raise TransientError("llm_circuit_open")
        client = self._client or httpx.AsyncClient(timeout=60.0)
        last_error: Exception | None = None
        input_tokens = 0
        output_tokens = 0
        saw_usage = False
        paid_unknown = False
        try:
            for attempt in range(self.max_retries):
                if attempt:
                    await asyncio.sleep(attempt * 0.5)
                try:
                    response = await client.post(
                        f"{self.base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                        json={
                            "model": self.model,
                            "temperature": 0,
                            "max_tokens": self.max_output_tokens,
                            "response_format": {"type": "json_object"},
                            "messages": [
                                {"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
                                {"role": "user", "content": text[:MAX_EXTRACT_CHARS]},
                            ],
                        },
                    )
                    response.raise_for_status()
                except httpx.HTTPError as exc:
                    if _is_permanent_http_status(exc):
                        raise PermanentError("llm_rejected", str(exc)) from exc
                    if _request_may_have_billed(exc):
                        paid_unknown = True
                    last_error = exc
                    continue
                try:
                    payload = response.json()
                except ValueError as exc:
                    paid_unknown = True
                    last_error = exc
                    continue
                usage = _completion_usage(payload)
                if usage is None:
                    paid_unknown = True
                else:
                    input_tokens += usage.input_tokens
                    output_tokens += usage.output_tokens
                    saw_usage = True
                try:
                    content = payload["choices"][0]["message"]["content"]
                except (KeyError, IndexError, TypeError) as exc:
                    last_error = exc
                    continue
                try:
                    metadata = Metadata.model_validate_json(content)
                except (ValidationError, TypeError, ValueError) as exc:
                    last_error = PermanentError("extraction_invalid", str(exc))
                    continue
                self.breaker.record_success()
                if paid_unknown:
                    return metadata, None
                if saw_usage:
                    return metadata, TokenUsage(input_tokens, output_tokens)
                return metadata, None
            self.breaker.record_failure()
            if isinstance(last_error, PermanentError):
                raise last_error
            error = TransientError("llm_unavailable", str(last_error))
            if paid_unknown:
                error.conservative_charge = True
            elif saw_usage:
                error.usage = TokenUsage(input_tokens, output_tokens)
            raise error
        finally:
            if self._client is None:
                await client.aclose()


def build_embedder(provider: str, base_url: str, api_key: str, model: str, dim: int) -> Embedder:
    if provider == "fake":
        return FakeEmbedder(dim)
    return OpenAIEmbedder(base_url, api_key, model, dim)


def build_metadata_extractor(
    provider: str,
    base_url: str,
    api_key: str,
    model: str,
    max_output_tokens: int = 500,
) -> MetadataExtractor:
    if provider == "fake":
        return FakeMetadataExtractor()
    return OpenAIMetadataExtractor(
        base_url, api_key, model, max_output_tokens=max_output_tokens
    )
