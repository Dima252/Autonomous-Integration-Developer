"""The run engine: scripted agents and a fake validator through the real graph and worker."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from aidev.agents.graph import should_stop
from aidev.agents.scripted import ScriptedAgents
from aidev.agents.state import Attempt, Diagnosis
from aidev.chat.store import RunStatus
from aidev.config import get_settings
from aidev.events.bus import EventType, StoredEvent
from aidev.llm.types import RunBudgetExceededError
from aidev.runs.checkpoints import serializer
from aidev.runs.queue import ClaimedRun
from aidev.runs.worker import Worker, WorkerConfig
from aidev.validation.models import Check, CheckResult, Failure, Report, Status
from aidev.validation.validator import OnResult
from aidev.validation.workspace import Workspace
from tests.chat_fakes import MemoryBus
from tests.llm_fakes import MemoryLedger

FAST = WorkerConfig(max_fixes=5, lease_s=5, renew_s=0.01, poll_s=0.01)


class MemoryQueue:
    def __init__(self, systems: tuple[str, ...] = ("stripe", "slack")) -> None:
        self.id = uuid4()
        self.systems = systems
        self.status = RunStatus.QUEUED
        self.worker: str | None = None
        self.attempts = 0

    async def claim(self, worker: str, lease_s: float) -> ClaimedRun | None:
        if self.status is not RunStatus.QUEUED:
            return None
        self.status, self.worker, self.attempts = RunStatus.RUNNING, worker, self.attempts + 1
        return ClaimedRun(self.id, "alert slack", self.systems, self.attempts, datetime.now(UTC))

    async def renew(self, run_id: UUID, worker: str, lease_s: float) -> bool:
        return self.worker == worker

    async def finish(self, run_id: UUID, worker: str, status: RunStatus) -> bool:
        if self.worker != worker:
            return False
        self.status, self.worker = status, None
        return True

    async def release(self, run_id: UUID, worker: str) -> None:
        if self.worker == worker:
            self.status, self.worker, self.attempts = RunStatus.QUEUED, None, self.attempts - 1


def report(*failed: Check, kind: str = "x") -> Report:
    def result(check: Check) -> CheckResult:
        if check not in failed:
            return CheckResult(check, Status.PASS, "ok")
        failure = Failure(check, kind, "app/main.py", "broken")
        return CheckResult(check, Status.FAIL, "broken", failures=(failure,))

    return Report(tuple(result(c) for c in (Check.INSTALL, Check.PYRIGHT, Check.PYTEST)))


class FakeValidator:
    """Answers with the given reports in turn; the last one repeats."""

    def __init__(self, *reports: Report) -> None:
        self.reports = list(reports)
        self.seen: list[dict[str, str]] = []

    async def __call__(self, workspace: Workspace, on_result: OnResult | None = None) -> Report:
        result = self.reports[min(len(self.seen), len(self.reports) - 1)]
        self.seen.append(dict(workspace.files))
        for r in result.results:
            if on_result:
                await on_result(r)
        return result


class Agents(ScriptedAgents):
    """Scripted, but every version of the code differs, and calls are counted."""

    def __init__(self) -> None:
        super().__init__(get_settings().corpus_dir)
        self.calls: list[str] = []

    async def analyze(self, state, ctx):
        self.calls.append("analyze")
        return await super().analyze(state, ctx)

    async def code(self, state, ctx):
        self.calls.append("code")
        n = len(state.get("attempts", [])) + 1
        return {**state.get("files", {}), "app/main.py": f"v = {n}\n", f"app/v{n}.py": ""}


class Harness:
    def __init__(self, validate, agents=None, config: WorkerConfig = FAST) -> None:
        self.queue, self.bus = MemoryQueue(), MemoryBus()
        self.agents = agents or Agents()
        self.checkpointer = InMemorySaver(serde=serializer())
        self.validate = validate
        self.config = config

    def worker(self, name: str = "a") -> Worker:
        return Worker(
            name,
            self.queue,
            self.bus,
            MemoryLedger(),
            self.agents,
            self.validate,
            self.checkpointer,
            self.config,
        )

    @property
    def events(self) -> list[StoredEvent]:
        return self.bus.events.get(self.queue.id, [])

    def of(self, type_: EventType) -> list[StoredEvent]:
        return [e for e in self.events if e.type is type_]


async def test_a_run_fixes_its_mistake_and_completes() -> None:
    agents = ScriptedAgents(get_settings().corpus_dir)
    h = Harness(FakeValidator(report(Check.PYRIGHT), report()), agents)

    assert await h.worker().run_once()

    assert h.queue.status is RunStatus.COMPLETED
    assert [(e.type.value, e.node) for e in h.events if e.type is EventType.STEP_STARTED] == [
        ("step.started", n)
        for n in (
            "analyst",
            "researcher:stripe",
            "researcher:slack",
            "coder",
            "validator",
            "diagnostician",
            "coder",
            "validator",
        )
    ]
    first, second = h.validate.seen
    assert "verify_and_parse" in first["app/main.py"]
    assert "construct_event" in second["app/main.py"]
    # The fix changed one file, so only that one is sent again.
    assert [e.data["path"] for e in h.of(EventType.CODE_DELTA) if e.data["iteration"] == 2] == [
        "app/main.py"
    ]
    end = h.events[-1]
    assert (end.type, end.label) == (
        EventType.RUN_COMPLETED,
        "All 3 checks passed after 1 fix",
    )
    assert end.data["iterations"] == 2
    assert not await h.worker().run_once()  # nothing left


async def test_a_stopped_worker_hands_the_run_over_and_the_next_one_continues() -> None:
    started = asyncio.Event()

    class HangsOnce(FakeValidator):
        async def __call__(self, workspace, on_result=None):
            if not started.is_set():
                started.set()
                await asyncio.sleep(60)
            return await super().__call__(workspace, on_result)

    h = Harness(HangsOnce(report()))
    first = asyncio.create_task(h.worker("a").run_once())
    await asyncio.wait_for(started.wait(), 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (h.queue.status, h.queue.attempts) == (RunStatus.QUEUED, 0)

    assert await h.worker("b").run_once()

    assert h.queue.status is RunStatus.COMPLETED
    assert h.agents.calls == ["analyze", "code"]  # finished steps aren't repeated
    assert [e.label for e in h.of(EventType.RUN_STARTED)] == [
        "Run started",
        "Continuing after an interruption",
    ]


async def test_a_worker_that_lost_its_run_stops_and_stays_silent() -> None:
    started = asyncio.Event()

    async def hangs(workspace: Workspace, on_result: OnResult | None = None) -> Report:
        started.set()
        await asyncio.sleep(60)
        return report()

    h = Harness(hangs)
    task = asyncio.create_task(h.worker("a").run_once())
    await asyncio.wait_for(started.wait(), 5)
    h.queue.worker = "b"  # its lease ran out and another worker took over

    assert await asyncio.wait_for(task, 5)

    assert (h.queue.status, h.queue.worker) == (RunStatus.RUNNING, "b")
    assert not any(e.terminal for e in h.events)


async def test_a_worse_fix_is_rolled_back() -> None:
    worse = report(Check.PYRIGHT, Check.PYTEST)
    h = Harness(FakeValidator(report(Check.PYTEST), worse, report()))

    await h.worker().run_once()

    third = h.validate.seen[2]
    assert "app/v1.py" in third and "app/v2.py" not in third


async def test_stops_at_the_fix_limit_and_reports_the_best_version() -> None:
    kinds = iter("abcdef")
    reports = [report(Check.PYRIGHT, Check.PYTEST, kind=next(kinds)) for _ in range(2)]
    h = Harness(
        FakeValidator(report(Check.PYTEST), *reports), config=WorkerConfig(max_fixes=2, renew_s=1)
    )

    await h.worker().run_once()

    end = h.events[-1]
    assert h.queue.status is RunStatus.FAILED
    assert (end.data["reason"], end.data["iterations"]) == ("checks_failed", 3)
    assert end.data["best_iteration"] == 1
    assert "iteration 1, passes 2 of 3; failing: pytest" in end.label


@pytest.mark.parametrize(
    ("error", "reason"), [(RunBudgetExceededError("spent"), "budget"), (OSError("x"), "error")]
)
async def test_a_step_that_raises_ends_the_run_with_a_reason(error: Exception, reason: str) -> None:
    class Broken(Agents):
        async def diagnose(self, state, ctx) -> Diagnosis:
            raise error

    h = Harness(FakeValidator(report(Check.PYTEST)), Broken())

    await h.worker().run_once()

    end = h.events[-1]
    assert (end.type, end.data["reason"]) == (EventType.RUN_FAILED, reason)
    assert end.data["best_iteration"] == 1


async def test_a_run_that_keeps_killing_workers_is_given_up() -> None:
    h = Harness(FakeValidator(report()))
    h.queue.attempts = 3

    await h.worker().run_once()

    assert h.queue.status is RunStatus.FAILED
    assert h.events[-1].data["reason"] == "interrupted"
    assert h.agents.calls == []


def _attempts(*fingerprints: str) -> list[Attempt]:
    return [
        Attempt(iteration=n, files={}, checks=[], fingerprints=[f], passed=False, score=0)
        for n, f in enumerate(fingerprints, start=1)
    ]


def test_should_stop_when_stuck_or_out_of_fixes() -> None:
    stop: Callable[..., bool] = should_stop
    assert not stop(_attempts("a", "a"), max_fixes=5)
    assert stop(_attempts("a", "a", "a"), max_fixes=5)
    assert not stop(_attempts("a", "b", "a"), max_fixes=5)
    assert stop(_attempts("a", "b", "c"), max_fixes=2)
