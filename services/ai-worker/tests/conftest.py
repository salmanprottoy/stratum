from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from aiokafka.admin import AIOKafkaAdminClient, NewTopic


@pytest.fixture
async def topic() -> AsyncIterator[str]:
    name = f"documents.uploaded.e2e.{uuid4().hex[:8]}"
    brokers = [part.strip() for part in os.environ["TEST_KAFKA_BROKERS"].split(",") if part.strip()]
    admin = AIOKafkaAdminClient(bootstrap_servers=brokers)
    await admin.start()
    try:
        await admin.create_topics(
            [
                NewTopic(name, num_partitions=1, replication_factor=1),
                NewTopic(f"{name}.retry", num_partitions=1, replication_factor=1),
                NewTopic(f"{name}.dlq", num_partitions=1, replication_factor=1),
            ]
        )
        yield name
    finally:
        with contextlib.suppress(Exception):
            await admin.delete_topics([name, f"{name}.retry", f"{name}.dlq"])
        await admin.close()
