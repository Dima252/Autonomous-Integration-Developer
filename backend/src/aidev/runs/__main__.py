"""Run worker (needs Postgres, Redis and Docker).

uv run python -m aidev.runs worker          # take runs from the queue until stopped
uv run python -m aidev.runs worker --once   # execute one waiting run, if any, then exit
"""

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
from contextlib import suppress

from aidev.agents.scripted import ScriptedAgents
from aidev.config import Settings, get_settings
from aidev.events.bus import RedisEventBus
from aidev.infra import postgres, redis
from aidev.llm.meter import PostgresLedger
from aidev.runs.checkpoints import open_checkpointer
from aidev.runs.queue import PostgresRunQueue
from aidev.runs.worker import Worker, WorkerConfig
from aidev.validation.sandbox import DockerSandbox
from aidev.validation.specs import SpecLibrary
from aidev.validation.validator import Validator


async def _worker(settings: Settings, once: bool) -> None:
    sandbox = DockerSandbox(settings.sandbox_image)
    await sandbox.ensure_image()
    db = postgres.create_engine(settings.database_url)
    events = redis.create_client(settings.redis_url)
    try:
        with open_checkpointer(settings.database_url) as checkpointer:
            worker = Worker(
                f"{socket.gethostname()}:{os.getpid()}",
                PostgresRunQueue(db),
                RedisEventBus(events),
                PostgresLedger(db),
                ScriptedAgents(settings.corpus_dir),
                Validator(sandbox, SpecLibrary(settings.data_dir / "specs")).validate,
                checkpointer,
                WorkerConfig(max_fixes=settings.run_max_fixes),
            )
            if once:
                await worker.run_once()
                return
            task = asyncio.ensure_future(worker.run_forever())
            # Windows has no signal handlers here; Ctrl+C cancels through asyncio.run.
            with suppress(NotImplementedError):
                asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
            logging.getLogger(__name__).info("worker %s is waiting for runs", worker.name)
            with suppress(asyncio.CancelledError):
                await task
    finally:
        await events.aclose()
        await db.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m aidev.runs")
    sub = parser.add_subparsers(dest="cmd", required=True)
    work = sub.add_parser("worker", help="execute queued runs")
    work.add_argument("--once", action="store_true", help="execute one waiting run, then exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    settings = get_settings()
    if settings.agents == "off":
        sys.exit("AGENTS is off (see .env.example): there is nothing to run")
    with suppress(KeyboardInterrupt):
        asyncio.run(_worker(settings, args.once))


if __name__ == "__main__":
    main()
