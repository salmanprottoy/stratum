from __future__ import annotations

import pytest

from stratum_worker.config import ConfigError, Settings


def test_loads_local_defaults(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.delenv("BROKER_BACKEND", raising=False)
    monkeypatch.delenv("LEASE_SWEEP_SECONDS", raising=False)
    monkeypatch.delenv("LEASE_SWEEP_BATCH", raising=False)
    settings = Settings.from_env()
    assert settings.broker_backend == "kafka"
    assert settings.kafka_topic == "documents.uploaded.v1"
    assert settings.chunk_size == 1000
    assert settings.max_attempts == 3
    assert settings.claim_lease_seconds == 600
    assert settings.lease_sweep_seconds == 60
    assert settings.lease_sweep_batch == 100


def test_requires_database_url(monkeypatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_rejects_unknown_broker(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv("BROKER_BACKEND", "rabbitmq")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_rejects_overlap_larger_than_chunk(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv("CHUNK_SIZE", "100")
    monkeypatch.setenv("CHUNK_OVERLAP", "100")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_rejects_zero_lease_sweep_interval(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv("LEASE_SWEEP_SECONDS", "0")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_loads_limit_and_spend_defaults(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    for name in (
        "AI_MONTHLY_BUDGET_USD",
        "EMBEDDING_PRICE_PER_MILLION_TOKENS",
        "LLM_INPUT_PRICE_PER_MILLION_TOKENS",
        "LLM_OUTPUT_PRICE_PER_MILLION_TOKENS",
        "LLM_MAX_OUTPUT_TOKENS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert settings.ai_monthly_budget_micros == 10_000_000
    assert settings.embedding_price_micros_per_million == 20_000
    assert settings.llm_input_price_micros_per_million == 150_000
    assert settings.llm_output_price_micros_per_million == 600_000
    assert settings.llm_max_output_tokens == 500


def test_reads_limit_and_spend_overrides(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv("AI_MONTHLY_BUDGET_USD", "2.5")
    monkeypatch.setenv("EMBEDDING_PRICE_PER_MILLION_TOKENS", "0.01")
    monkeypatch.setenv("LLM_INPUT_PRICE_PER_MILLION_TOKENS", "0.20")
    monkeypatch.setenv("LLM_OUTPUT_PRICE_PER_MILLION_TOKENS", "0.80")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "123")
    settings = Settings.from_env()
    assert settings.ai_monthly_budget_micros == 2_500_000
    assert settings.embedding_price_micros_per_million == 10_000
    assert settings.llm_input_price_micros_per_million == 200_000
    assert settings.llm_output_price_micros_per_million == 800_000
    assert settings.llm_max_output_tokens == 123


@pytest.mark.parametrize(
    "name,value",
    [
        ("AI_MONTHLY_BUDGET_USD", "-1"),
        ("AI_MONTHLY_BUDGET_USD", "NaN"),
        ("EMBEDDING_PRICE_PER_MILLION_TOKENS", "-0.01"),
        ("LLM_INPUT_PRICE_PER_MILLION_TOKENS", "soon"),
        ("LLM_OUTPUT_PRICE_PER_MILLION_TOKENS", "-1"),
        ("LLM_MAX_OUTPUT_TOKENS", "0"),
    ],
)
def test_rejects_invalid_limit_and_spend_settings(monkeypatch, name, value) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_rejects_wrong_embedding_dimension(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv("EMBEDDING_DIM", "768")
    with pytest.raises(ConfigError):
        Settings.from_env()


def test_sweeper_settings_only_requires_database_url(monkeypatch) -> None:
    from stratum_worker.config import SweeperSettings

    monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/stratum")
    monkeypatch.setenv("BROKER_BACKEND", "servicebus")
    monkeypatch.delenv("SERVICEBUS_FQDN", raising=False)
    monkeypatch.setenv("STORAGE_BACKEND", "azure")
    monkeypatch.delenv("STORAGE_ACCOUNT_URL", raising=False)
    monkeypatch.delenv("STORAGE_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("CLAIM_LEASE_SECONDS", "900")
    monkeypatch.setenv("LEASE_SWEEP_SECONDS", "30")
    monkeypatch.setenv("LEASE_SWEEP_BATCH", "50")

    settings = SweeperSettings.from_env()
    assert settings.database_url == "postgres://user:pass@localhost:5432/stratum"
    assert settings.claim_lease_seconds == 900
    assert settings.lease_sweep_seconds == 30
    assert settings.lease_sweep_batch == 50


def test_sweeper_settings_rejects_missing_database_url(monkeypatch) -> None:
    from stratum_worker.config import SweeperSettings

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(ConfigError):
        SweeperSettings.from_env()


def test_sweeper_settings_rejects_invalid_values(monkeypatch) -> None:
    from stratum_worker.config import SweeperSettings

    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("LEASE_SWEEP_SECONDS", "0")
    with pytest.raises(ConfigError):
        SweeperSettings.from_env()
