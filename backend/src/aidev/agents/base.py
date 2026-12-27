"""What the graph needs from the agents, and what they get from it."""

from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from aidev.agents.state import Diagnosis, Evidence, RunState, Spec
from aidev.events.bus import EventBus, EventType, RunEvent
from aidev.llm.client import LLMClient
from aidev.validation.models import Report
from aidev.validation.validator import OnResult
from aidev.validation.workspace import Workspace

Validate = Callable[[Workspace, OnResult | None], Awaitable[Report]]


@dataclass
class RunContext:
    """One run's connections to the outside: its event stream, its LLM and its spend."""

    run_id: UUID
    bus: EventBus
    spent: Callable[[], Awaitable[float]]
    llm: LLMClient | None = None  # None for scripted runs

    async def emit(
        self,
        type: EventType,
        label: str,
        node: str | None = None,
        data: Mapping[str, Any] | None = None,
    ) -> None:
        await self.bus.publish(self.run_id, RunEvent(type, label, node, dict(data or {})))

    @asynccontextmanager
    async def step(self, node: str, label: str) -> AsyncGenerator["Step"]:
        """Wraps a step's work in `step.started` and `step.completed`."""
        await self.emit(EventType.STEP_STARTED, label, node)
        step = Step(label)
        try:
            yield step
        except Exception:
            await self.emit(EventType.STEP_COMPLETED, "Stopped", node, {"ok": False})
            raise
        data = {"ok": step.ok, "cost_usd": round(await self.spent(), 6)}
        await self.emit(EventType.STEP_COMPLETED, step.label, node, data)


@dataclass
class Step:
    label: str  # shown when the step completes
    ok: bool = True


class Agents(Protocol):
    """The LLM's part of a run. The graph owns the order, the events and the limits.

    A step can run twice if a worker dies during it, so agents return their results and
    leave recording them to the graph."""

    async def analyze(self, state: RunState, ctx: RunContext) -> Spec: ...

    async def research(self, provider: str, state: RunState, ctx: RunContext) -> list[Evidence]: ...

    async def tests(self, state: RunState, ctx: RunContext) -> dict[str, str]: ...

    async def code(self, state: RunState, ctx: RunContext) -> dict[str, str]:
        """The full set of files. On a fix, `state["files"]` is the version to change and
        the last diagnosis says how."""
        ...

    async def diagnose(self, state: RunState, ctx: RunContext) -> Diagnosis: ...
