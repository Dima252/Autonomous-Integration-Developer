"""Takes runs from the queue and executes them, one at a time."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver

from aidev.agents.base import Agents, RunContext, Validate
from aidev.agents.graph import build_graph
from aidev.agents.state import Attempt, best_attempt
from aidev.chat.store import RunStatus
from aidev.events.bus import EventBus, EventType, RunEvent
from aidev.llm.client import LLMClient
from aidev.llm.meter import UsageLedger
from aidev.llm.types import BudgetExceededError, RunBudgetExceededError
from aidev.runs.queue import ClaimedRun, RunQueue

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerConfig:
    max_fixes: int = 5
    lease_s: float = 60
    renew_s: float = 15
    poll_s: float = 1
    max_attempts: int = 3  # workers that may die on a run before it is given up


class Worker:
    def __init__(
        self,
        name: str,
        queue: RunQueue,
        bus: EventBus,
        ledger: UsageLedger,
        agents: Agents,
        validate: Validate,
        checkpointer: BaseCheckpointSaver[Any],
        config: WorkerConfig | None = None,
        llm_for: Callable[[UUID], LLMClient] | None = None,
    ) -> None:
        self.name = name
        self.queue = queue
        self.bus = bus
        self.ledger = ledger
        self.agents = agents
        self.validate = validate
        self.checkpointer = checkpointer
        self.config = config or WorkerConfig()
        self.llm_for = llm_for

    async def run_forever(self) -> None:
        while True:
            try:
                worked = await self.run_once()
            except Exception:
                # The database or Redis is away. The run's lease covers what we held.
                log.exception("worker error; retrying")
                worked = False
            if not worked:
                await asyncio.sleep(self.config.poll_s)

    async def run_once(self) -> bool:
        """Executes one run if there is one. A cancelled worker hands its run back."""
        run = await self.queue.claim(self.name, self.config.lease_s)
        if run is None:
            return False
        log.info("run %s: started (attempt %d)", run.id, run.attempts)
        work = asyncio.create_task(self._execute(run))
        renewing = asyncio.create_task(self._keep_lease(run.id))
        try:
            await asyncio.wait({work, renewing}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                await work
            else:
                log.warning("run %s: lost to another worker", run.id)
        except asyncio.CancelledError:
            await _cancel(work)
            await self.queue.release(run.id, self.name)
            log.info("run %s: handed back", run.id)
            raise
        finally:
            await _cancel(work)
            await _cancel(renewing)
        return True

    async def _keep_lease(self, run_id: UUID) -> None:
        """Returns when the run no longer belongs to this worker."""
        expires = time.monotonic() + self.config.lease_s
        while time.monotonic() < expires:
            await asyncio.sleep(self.config.renew_s)
            try:
                if not await self.queue.renew(run_id, self.name, self.config.lease_s):
                    return
                expires = time.monotonic() + self.config.lease_s
            except Exception:
                log.warning("run %s: couldn't renew the lease", run_id, exc_info=True)

    async def _execute(self, run: ClaimedRun) -> None:
        if run.attempts > self.config.max_attempts:
            label = f"Stopped: the run was interrupted {run.attempts - 1} times"
            await self._end(run, RunStatus.FAILED, label, {"reason": "interrupted"})
            return

        async def spent() -> float:
            return await self.ledger.run_cost(run.id)

        ctx = RunContext(run.id, self.bus, spent, self.llm_for(run.id) if self.llm_for else None)
        graph = build_graph(
            self.agents, self.validate, ctx, self.checkpointer, self.config.max_fixes
        )
        config: RunnableConfig = {"configurable": {"thread_id": str(run.id)}}
        saved = await graph.aget_state(config)
        label = "Continuing after an interruption" if saved.values else "Run started"
        data = {"request": run.request, "systems": list(run.systems)}
        await ctx.emit(EventType.RUN_STARTED, label, data=data)
        reason = "checks_failed"
        try:
            if not saved.values:
                start = {"request": run.request, "systems": list(run.systems)}
                await graph.ainvoke(start, config, durability="sync")  # pyright: ignore[reportArgumentType]
            elif saved.next:
                await graph.ainvoke(None, config, durability="sync")
        except RunBudgetExceededError:
            reason = "budget"
        except BudgetExceededError:
            reason = "monthly_budget"
        except Exception:
            log.exception("run %s failed", run.id)
            reason = "error"
        attempts = (await graph.aget_state(config)).values.get("attempts", [])
        await self._conclude(run, attempts, reason, await spent())

    async def _conclude(
        self, run: ClaimedRun, attempts: list[Attempt], reason: str, cost: float
    ) -> None:
        best = best_attempt(attempts)
        duration = (datetime.now(UTC) - run.created_at).total_seconds()
        data: dict[str, Any] = {
            "iterations": len(attempts),
            "cost_usd": round(cost, 6),
            "duration_s": round(duration, 1),
        }
        if best is not None and best.passed:
            fixes = len(attempts) - 1
            how = {0: "on the first try", 1: "after 1 fix"}.get(fixes, f"after {fixes} fixes")
            summary = f"All {len(best.checks)} checks passed {how}"
            await self._end(run, RunStatus.COMPLETED, summary, {"summary": summary, **data})
            return
        why = {
            "checks_failed": "Stopped without a version that passes every check",
            "budget": "Stopped: the run's budget is spent",
            "monthly_budget": "Stopped: the monthly budget is spent",
            "error": "Stopped by an internal error",
        }[reason]
        if best is not None:
            why += (
                f". The best one, iteration {best.iteration}, passes {best.score} of "
                f"{len(best.checks)}; failing: {', '.join(c.check for c in best.failed)}"
            )
            data["best_iteration"] = best.iteration
        await self._end(run, RunStatus.FAILED, why, {"reason": reason, **data})

    async def _end(
        self, run: ClaimedRun, status: RunStatus, label: str, data: dict[str, Any]
    ) -> None:
        # Publish first. Dying between the two repeats the last event, which is harmless;
        # the other order could leave viewers waiting for an end that never comes.
        if not await self.queue.renew(run.id, self.name, self.config.lease_s):
            return
        done = status is RunStatus.COMPLETED
        type_ = EventType.RUN_COMPLETED if done else EventType.RUN_FAILED
        await self.bus.publish(run.id, RunEvent(type_, label, data=data))
        await self.queue.finish(run.id, self.name, status)
        log.info("run %s: %s (%s)", run.id, status, label)


async def _cancel(task: asyncio.Task[None]) -> None:
    if not task.done():
        task.cancel()
        await asyncio.wait({task})
