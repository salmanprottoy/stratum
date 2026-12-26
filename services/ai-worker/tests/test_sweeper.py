from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import stratum_worker.sweeper as sweeper
from stratum_worker.sweeper import run_sweeper


class FakeRepo:
    def __init__(self) -> None:
        self.calls = 0
        self.limits: list[int] = []

    async def requeue_stale(self, limit: int) -> int:
        self.calls += 1
        self.limits.append(limit)
        return 1


async def test_sweeper_runs_until_cancelled() -> None:
    repo = FakeRepo()
    task = asyncio.create_task(run_sweeper(repo, 0.01, 25))
    await asyncio.sleep(0.03)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert repo.calls >= 1
    assert repo.limits[0] == 25


class FlakyRepo:
    def __init__(self) -> None:
        self.calls = 0

    async def requeue_stale(self, limit: int) -> int:
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("database unavailable")
        return 0


async def test_sweeper_keeps_running_after_a_database_error() -> None:
    repo = FlakyRepo()
    task = asyncio.create_task(run_sweeper(repo, 0.01, 25))
    await asyncio.sleep(0.03)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert repo.calls >= 2


class EntrypointRepo:
    def __init__(self) -> None:
        self.calls = 0
        self.closed = False

    async def requeue_stale(self, limit: int) -> int:
        self.calls += 1
        return 0

    async def close(self) -> None:
        self.closed = True


async def test_entrypoint_starts_and_closes_the_repository(monkeypatch) -> None:
    repo = EntrypointRepo()
    settings = SimpleNamespace(
        database_url="postgres://test",
        claim_lease_seconds=600,
        lease_sweep_seconds=0.01,
        lease_sweep_batch=5,
    )

    async def fake_connect(cls, dsn, lease_seconds=600):
        return repo

    monkeypatch.setattr(
        sweeper.SweeperSettings, "from_env", classmethod(lambda cls: settings)
    )
    monkeypatch.setattr(sweeper.Repository, "connect", classmethod(fake_connect))

    await asyncio.wait_for(sweeper.amain(), 0.05)

    assert repo.calls >= 1
    assert repo.closed is True
