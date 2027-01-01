"""Start with python -m app.worker.main in a separate process from the API."""

import asyncio
import logging
import signal

from app.config.settings import settings
from app.db import create_pool
from app.db.worker import WorkerQueue
from app.llm.factory import build_provider
from app.llm.schemas import AnalysisBatch
from app.worker.graph import Worker

logger = logging.getLogger(__name__)


async def main() -> None:
    worker_settings = settings.worker
    pool = create_pool(worker_settings, max_size=2)
    provider = build_provider(settings.llm, AnalysisBatch)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with pool:
        worker = Worker(WorkerQueue(pool, worker_settings), provider)
        while not stop.is_set():
            try:
                if await worker.run_once():
                    continue
            except Exception as exc:  # noqa: BLE001 - process boundary
                # An interrupted job becomes claimable on lease expiry. Do not
                # leak prompts, SQL parameters or third-party errors to logs.
                logger.error("worker_failure=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(
                    stop.wait(), timeout=worker_settings.worker_poll_seconds
                )
            except TimeoutError:
                pass


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
