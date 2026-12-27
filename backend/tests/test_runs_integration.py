"""The queue and the checkpoints against real Postgres."""

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine

from aidev.agents.scripted import ScriptedAgents
from aidev.chat.store import PostgresChatStore, RunStatus
from aidev.config import get_settings
from aidev.events.bus import EventType
from aidev.infra import postgres
from aidev.llm.meter import PostgresLedger, Service, UsageRecord
from aidev.llm.tables import usage_ledger
from aidev.llm.types import Usage
from aidev.runs.checkpoints import open_checkpointer
from aidev.runs.queue import PostgresRunQueue
from aidev.runs.worker import Worker, WorkerConfig
from aidev.validation.models import Check
from tests.chat_fakes import MemoryBus
from tests.test_runs import FakeValidator, report

pytestmark = pytest.mark.integration


@pytest.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = postgres.create_engine(get_settings().database_url)
    yield engine
    await engine.dispose()


async def queued_run(engine: AsyncEngine) -> UUID:
    store = PostgresChatStore(engine)
    run_id = await store.create_run(await store.create_conversation(), "x", ["stripe"])
    assert await PostgresRunQueue(engine, only=run_id).claim("early", 60) is None
    await store.set_run_status(run_id, RunStatus.QUEUED)
    return run_id


async def test_one_worker_gets_a_run_and_a_dead_ones_run_is_taken_over(engine: AsyncEngine) -> None:
    run_id = await queued_run(engine)
    queue = PostgresRunQueue(engine, only=run_id)

    claims = await asyncio.gather(*(queue.claim(f"w{i}", 0.3) for i in range(5)))
    [(first, run)] = [(f"w{i}", c) for i, c in enumerate(claims) if c]
    assert (run.id, run.request, run.systems, run.attempts) == (run_id, "x", ("stripe",), 1)

    await asyncio.sleep(0.5)  # the lease runs out
    second = await queue.claim("next", 60)
    assert second is not None and second.attempts == 2
    assert not await queue.renew(run_id, first, 60)
    assert not await queue.finish(run_id, first, RunStatus.COMPLETED)

    await queue.release(run_id, "next")
    again = await queue.claim("last", 60)
    assert again is not None and again.attempts == 2  # a clean handover isn't counted
    assert await queue.finish(run_id, "last", RunStatus.COMPLETED)
    assert await queue.claim("late", 60) is None


async def test_a_run_continues_from_its_checkpoint_in_a_new_process(engine: AsyncEngine) -> None:
    run_id = await queued_run(engine)
    bus, queue = MemoryBus(), PostgresRunQueue(engine, only=run_id)
    reached = asyncio.Event()

    class HangsOnSecond(FakeValidator):
        async def __call__(self, workspace, on_result=None):
            if len(self.seen) == 1 and not reached.is_set():
                reached.set()
                await asyncio.sleep(60)
            return await super().__call__(workspace, on_result)

    validate = HangsOnSecond(report(Check.PYRIGHT), report())

    async def work(name: str) -> None:
        with open_checkpointer(get_settings().database_url) as saver:
            agents = ScriptedAgents(get_settings().corpus_dir)
            config = WorkerConfig(lease_s=30, renew_s=5)
            worker = Worker(
                name, queue, bus, PostgresLedger(engine), agents, validate, saver, config
            )
            await worker.run_once()

    first = asyncio.create_task(work("a"))
    await asyncio.wait_for(reached.wait(), 20)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await work("b")

    events = bus.events[run_id]
    assert events[-1].type is EventType.RUN_COMPLETED
    assert events[-1].data["iterations"] == 2
    starts = [e.node for e in events if e.type is EventType.STEP_STARTED]
    assert starts.count("analyst") == 1 and starts.count("diagnostician") == 1


async def test_run_cost_sums_only_that_run(engine: AsyncEngine) -> None:
    ledger, run_id = PostgresLedger(engine), uuid4()
    # Removed afterwards: the ledger's rows count toward this month's spend cap.
    mine = delete(usage_ledger).where(usage_ledger.c.operation == "test-run-cost")
    try:
        for owner, cost in ((run_id, 0.01), (run_id, 0.02), (uuid4(), 0.04), (None, 0.08)):
            await ledger.add(
                UsageRecord(Service.ANTHROPIC, "m", "test-run-cost", Usage(), cost, run_id=owner)
            )
        assert await ledger.run_cost(run_id) == pytest.approx(0.03)
        assert await ledger.run_cost(uuid4()) == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(mine)
