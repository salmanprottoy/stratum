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


def test_rejects_wrong_embedding_dimension(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
    monkeypatch.setenv("EMBEDDING_DIM", "768")
    with pytest.raises(ConfigError):
        Settings.from_env()
