from __future__ import annotations

import os
from dataclasses import dataclass, field

from .spend import usd_to_micros


class ConfigError(RuntimeError):
    """Raised when the environment is not usable."""


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required")
    return value


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc


def _usd_micros(name: str, default: str) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        raw = default
    try:
        return usd_to_micros(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a non-negative USD amount") from exc


@dataclass(frozen=True)
class Settings:
    database_url: str
    broker_backend: str = "kafka"
    kafka_brokers: list[str] = field(default_factory=lambda: ["localhost:19092"])
    kafka_topic: str = "documents.uploaded.v1"
    kafka_group: str = "stratum-ai-worker"
    servicebus_fqdn: str = ""
    servicebus_queue: str = "documents"
    storage_backend: str = "azurite"
    storage_connection_string: str = ""
    storage_account_url: str = ""
    blob_container: str = "documents"
    embedding_provider: str = "fake"
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_api_key: str = ""
    embedding_model: str = "text-embedding-3-small"
    embedding_dim: int = 1536
    llm_provider: str = "fake"
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    ai_monthly_budget_micros: int = 10_000_000
    embedding_price_micros_per_million: int = 20_000
    llm_input_price_micros_per_million: int = 150_000
    llm_output_price_micros_per_million: int = 600_000
    llm_max_output_tokens: int = 500
    max_attempts: int = 3
    retry_base_seconds: float = 1.0
    claim_lease_seconds: int = 600
    lease_sweep_seconds: int = 60
    lease_sweep_batch: int = 100
    chunk_size: int = 1000
    chunk_overlap: int = 150
    max_document_bytes: int = 32 << 20
    otlp_endpoint: str = ""
    metrics_port: int = 9090

    @classmethod
    def from_env(cls) -> Settings:
        brokers = [
            b.strip()
            for b in _env("KAFKA_BROKERS", "localhost:19092").split(",")
            if b.strip()
        ]
        settings = cls(
            database_url=_required("DATABASE_URL"),
            broker_backend=_env("BROKER_BACKEND", "kafka"),
            kafka_brokers=brokers,
            kafka_topic=_env("KAFKA_TOPIC", "documents.uploaded.v1"),
            kafka_group=_env("KAFKA_GROUP_ID", "stratum-ai-worker"),
            servicebus_fqdn=os.getenv("SERVICEBUS_FQDN", "").strip(),
            servicebus_queue=_env("SERVICEBUS_QUEUE", "documents"),
            storage_backend=_env("STORAGE_BACKEND", "azurite"),
            storage_connection_string=os.getenv("STORAGE_CONNECTION_STRING", "").strip(),
            storage_account_url=os.getenv("STORAGE_ACCOUNT_URL", "").strip(),
            blob_container=_env("BLOB_CONTAINER", "documents"),
            embedding_provider=_env("EMBEDDING_PROVIDER", "fake"),
            embedding_base_url=_env("EMBEDDING_BASE_URL", "https://api.openai.com/v1"),
            embedding_api_key=os.getenv("EMBEDDING_API_KEY", "").strip(),
            embedding_model=_env("EMBEDDING_MODEL", "text-embedding-3-small"),
            embedding_dim=_int("EMBEDDING_DIM", 1536),
            llm_provider=_env("LLM_PROVIDER", "fake"),
            llm_base_url=_env("LLM_BASE_URL", "https://api.openai.com/v1"),
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_model=_env("LLM_MODEL", "gpt-4o-mini"),
            ai_monthly_budget_micros=_usd_micros("AI_MONTHLY_BUDGET_USD", "10"),
            embedding_price_micros_per_million=_usd_micros(
                "EMBEDDING_PRICE_PER_MILLION_TOKENS", "0.02"
            ),
            llm_input_price_micros_per_million=_usd_micros(
                "LLM_INPUT_PRICE_PER_MILLION_TOKENS", "0.15"
            ),
            llm_output_price_micros_per_million=_usd_micros(
                "LLM_OUTPUT_PRICE_PER_MILLION_TOKENS", "0.60"
            ),
            llm_max_output_tokens=_int("LLM_MAX_OUTPUT_TOKENS", 500),
            max_attempts=_int("MAX_ATTEMPTS", 3),
            retry_base_seconds=_float("RETRY_BASE_SECONDS", 1.0),
            claim_lease_seconds=_int("CLAIM_LEASE_SECONDS", 600),
            lease_sweep_seconds=_int("LEASE_SWEEP_SECONDS", 60),
            lease_sweep_batch=_int("LEASE_SWEEP_BATCH", 100),
            chunk_size=_int("CHUNK_SIZE", 1000),
            chunk_overlap=_int("CHUNK_OVERLAP", 150),
            max_document_bytes=_int("MAX_DOCUMENT_BYTES", 32 << 20),
            otlp_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip(),
            metrics_port=_int("METRICS_PORT", 9090),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.broker_backend not in {"kafka", "servicebus"}:
            raise ConfigError("BROKER_BACKEND must be kafka or servicebus")
        if self.broker_backend == "kafka" and not self.kafka_brokers:
            raise ConfigError("KAFKA_BROKERS is required for the kafka backend")
        if self.broker_backend == "servicebus" and not self.servicebus_fqdn:
            raise ConfigError("SERVICEBUS_FQDN is required for the servicebus backend")
        if self.storage_backend not in {"azurite", "azure"}:
            raise ConfigError("STORAGE_BACKEND must be azurite or azure")
        if self.storage_backend == "azurite" and not self.storage_connection_string:
            raise ConfigError("STORAGE_CONNECTION_STRING is required for the azurite backend")
        if self.storage_backend == "azure" and not self.storage_account_url:
            raise ConfigError("STORAGE_ACCOUNT_URL is required for the azure backend")
        if self.embedding_provider not in {"fake", "openai"}:
            raise ConfigError("EMBEDDING_PROVIDER must be fake or openai")
        if self.llm_provider not in {"fake", "openai"}:
            raise ConfigError("LLM_PROVIDER must be fake or openai")
        if self.embedding_dim != 1536:
            raise ConfigError("EMBEDDING_DIM must be 1536 to match the schema")
        for name in (
            "ai_monthly_budget_micros",
            "embedding_price_micros_per_million",
            "llm_input_price_micros_per_million",
            "llm_output_price_micros_per_million",
        ):
            if getattr(self, name) < 0:
                raise ConfigError(f"{name.upper()} must be non-negative")
        if self.llm_max_output_tokens < 1:
            raise ConfigError("LLM_MAX_OUTPUT_TOKENS must be at least 1")
        if self.max_attempts < 1:
            raise ConfigError("MAX_ATTEMPTS must be at least 1")
        if self.claim_lease_seconds < 1:
            raise ConfigError("CLAIM_LEASE_SECONDS must be at least 1")
        if self.lease_sweep_seconds < 1:
            raise ConfigError("LEASE_SWEEP_SECONDS must be at least 1")
        if self.lease_sweep_batch < 1:
            raise ConfigError("LEASE_SWEEP_BATCH must be at least 1")
        if self.chunk_overlap >= self.chunk_size:
            raise ConfigError("CHUNK_OVERLAP must be smaller than CHUNK_SIZE")


@dataclass(frozen=True)
class SweeperSettings:
    """Postgres-only configuration for the stale lease sweeper."""

    database_url: str
    claim_lease_seconds: int = 600
    lease_sweep_seconds: int = 60
    lease_sweep_batch: int = 100

    @classmethod
    def from_env(cls) -> SweeperSettings:
        settings = cls(
            database_url=_required("DATABASE_URL"),
            claim_lease_seconds=_int("CLAIM_LEASE_SECONDS", 600),
            lease_sweep_seconds=_int("LEASE_SWEEP_SECONDS", 60),
            lease_sweep_batch=_int("LEASE_SWEEP_BATCH", 100),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.claim_lease_seconds < 1:
            raise ConfigError("CLAIM_LEASE_SECONDS must be at least 1")
        if self.lease_sweep_seconds < 1:
            raise ConfigError("LEASE_SWEEP_SECONDS must be at least 1")
        if self.lease_sweep_batch < 1:
            raise ConfigError("LEASE_SWEEP_BATCH must be at least 1")
