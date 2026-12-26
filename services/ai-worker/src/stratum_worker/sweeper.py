from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from .config import SweeperSettings
from .repository import Repository

logger = logging.getLogger(__name__)


async def run_sweeper(
    repo: Repository, interval_seconds: float, batch_size: int
) -> None:
    """Recover expired document leases until the task is cancelled."""
    while True:
        try:
            requeued = await repo.requeue_stale(batch_size)
            if requeued:
                logger.warning(
                    "requeued stale documents", extra={"count": requeued}
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("stale lease sweep failed")
        await asyncio.sleep(interval_seconds)


async def amain() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    settings = SweeperSettings.from_env()
    repo = await Repository.connect(settings.database_url, settings.claim_lease_seconds)
    task = asyncio.create_task(
        run_sweeper(repo, settings.lease_sweep_seconds, settings.lease_sweep_batch)
    )
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, task.cancel)

    logger.info(
        "stale lease sweeper started",
        extra={
            "interval_seconds": settings.lease_sweep_seconds,
            "batch_size": settings.lease_sweep_batch,
        },
    )
    try:
        await task
    except asyncio.CancelledError:
        logger.info("stale lease sweeper stopping")
    finally:
        await repo.close()


def main() -> None:
    asyncio.run(amain())


if __name__ == "__main__":
    main()
