from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from .blobs import AzureBlobFetcher
from .config import Settings
from .consumer import WorkerLoop, build_broker, run
from .extract import TextExtractor
from .pipeline import Pipeline
from .providers import build_embedder, build_metadata_extractor
from .repository import Repository
from .spend import Pricing
from .telemetry import WorkerMetrics, setup_tracing, start_metrics

logger = logging.getLogger(__name__)


async def amain() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = Settings.from_env()

    metrics = WorkerMetrics()
    start_metrics(settings.metrics_port, metrics)
    shutdown_tracing = setup_tracing("stratum-ai-worker", settings.otlp_endpoint)

    repo = await Repository.connect(settings.database_url, settings.claim_lease_seconds)
    blobs = AzureBlobFetcher.from_settings(settings)
    extractor = TextExtractor(settings.max_document_bytes)
    embedder = build_embedder(
        settings.embedding_provider,
        settings.embedding_base_url,
        settings.embedding_api_key,
        settings.embedding_model,
        settings.embedding_dim,
    )
    metadata = build_metadata_extractor(
        settings.llm_provider,
        settings.llm_base_url,
        settings.llm_api_key,
        settings.llm_model,
        settings.llm_max_output_tokens,
    )
    pricing = Pricing(
        embedding_micros_per_million=(
            settings.embedding_price_micros_per_million
            if settings.embedding_provider == "openai"
            else 0
        ),
        llm_input_micros_per_million=(
            settings.llm_input_price_micros_per_million
            if settings.llm_provider == "openai"
            else 0
        ),
        llm_output_micros_per_million=(
            settings.llm_output_price_micros_per_million
            if settings.llm_provider == "openai"
            else 0
        ),
        monthly_budget_micros=settings.ai_monthly_budget_micros,
        llm_max_output_tokens=settings.llm_max_output_tokens,
    )
    pipeline = Pipeline(
        repo=repo,
        blobs=blobs,
        extractor=extractor,
        embedder=embedder,
        metadata=metadata,
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        max_bytes=settings.max_document_bytes,
        metrics=metrics,
        pricing=pricing,
    )
    worker = WorkerLoop(
        pipeline=pipeline,
        repo=repo,
        max_attempts=settings.max_attempts,
        retry_base_seconds=settings.retry_base_seconds,
        metrics=metrics,
    )
    broker = build_broker(settings)
    task = asyncio.create_task(run(broker, worker))
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, task.cancel)

    logger.info(
        "ai worker started",
        extra={"broker": settings.broker_backend, "topic": settings.kafka_topic},
    )
    try:
        await task
    except asyncio.CancelledError:
        logger.info("ai worker stopping")
    finally:
        await repo.close()
        shutdown_tracing()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
