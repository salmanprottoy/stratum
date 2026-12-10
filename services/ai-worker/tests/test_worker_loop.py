from __future__ import annotations

import asyncio

import pytest

from stratum_worker.consumer import WorkerLoop, run
from stratum_worker.pipeline import ACK, Outcome
from tests.fakes import FakeDelivery, FakePipeline, FakeRepo, make_event


def loop_with(outcome, repo=None, max_attempts: int = 3) -> WorkerLoop:
    return WorkerLoop(
        pipeline=FakePipeline(outcome),
        repo=repo or FakeRepo(),
        max_attempts=max_attempts,
        retry_base_seconds=1.0,
    )


def test_ack_settles_the_message() -> None:
    delivery = FakeDelivery(make_event(b"data"))
    asyncio.run(loop_with(ACK).handle(delivery))
    assert delivery.acked
    assert delivery.dead is None


def test_retry_schedules_the_next_attempt_with_backoff() -> None:
    delivery = FakeDelivery(make_event(b"data"), attempt=1)
    asyncio.run(loop_with(Outcome("retry", "blob_unavailable")).handle(delivery))
    assert delivery.retried == (2, 1.0)
    assert delivery.dead is None


def test_retry_backoff_doubles() -> None:
    delivery = FakeDelivery(make_event(b"data"), attempt=2)
    asyncio.run(loop_with(Outcome("retry", "blob_unavailable")).handle(delivery))
    assert delivery.retried == (3, 2.0)


def test_retry_exhaustion_fails_and_dead_letters() -> None:
    repo = FakeRepo()
    delivery = FakeDelivery(make_event(b"data"), attempt=3)
    asyncio.run(loop_with(Outcome("retry", "blob_unavailable"), repo=repo).handle(delivery))

    assert delivery.dead == "blob_unavailable"
    assert repo.failed == ["blob_unavailable"]
    assert delivery.retried is None


def test_busy_document_is_rescheduled_without_counting_against_max_attempts() -> None:
    repo = FakeRepo()
    delivery = FakeDelivery(make_event(b"data"), attempt=3)
    asyncio.run(loop_with(Outcome("retry", "document_busy"), repo=repo).handle(delivery))

    assert delivery.rescheduled is not None
    assert delivery.rescheduled >= 30.0
    assert delivery.retried is None
    assert delivery.dead is None
    assert repo.failed == []


def test_run_stops_the_broker_if_start_fails() -> None:
    class BrokenBroker:
        def __init__(self) -> None:
            self.stopped = False

        async def start(self) -> None:
            raise RuntimeError("start failed")

        async def stop(self) -> None:
            self.stopped = True

    broker = BrokenBroker()

    with pytest.raises(RuntimeError):
        asyncio.run(run(broker, loop_with(ACK)))

    assert broker.stopped is True


def test_dead_letter_settles_without_failing_again() -> None:
    repo = FakeRepo()
    delivery = FakeDelivery(make_event(b"data"))
    asyncio.run(loop_with(Outcome("dead_letter", "unsupported_content_type"), repo=repo).handle(delivery))

    assert delivery.dead == "unsupported_content_type"
    assert repo.failed == []
