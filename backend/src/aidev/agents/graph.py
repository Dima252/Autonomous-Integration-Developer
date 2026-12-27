"""The run as a LangGraph workflow (ADR 001, 020):

    analyst -> researcher -> coder -> validator -> done
                               ^          |
                               +-- diagnostician

The order and the limits live here, in code. The LLM decides inside the steps."""

import asyncio
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from aidev.agents.base import Agents, RunContext, Validate
from aidev.agents.state import (
    Attempt,
    CheckOutcome,
    Evidence,
    RunState,
    best_attempt,
)
from aidev.events.bus import EventType
from aidev.validation.models import CheckResult
from aidev.validation.workspace import Workspace

DOC_PROVIDERS = ("stripe", "slack", "github", "hubspot")
STUCK_AFTER = 3  # attempts in a row that fail in exactly the same way


def should_stop(attempts: list[Attempt], max_fixes: int) -> bool:
    if len(attempts) > max_fixes:
        return True
    last = [frozenset(a.fingerprints) for a in attempts[-STUCK_AFTER:]]
    return len(last) == STUCK_AFTER and bool(last[0]) and len(set(last)) == 1


def build_graph(
    agents: Agents,
    validate: Validate,
    ctx: RunContext,
    checkpointer: BaseCheckpointSaver[Any] | None,
    max_fixes: int,
) -> CompiledStateGraph[RunState, Any, RunState, RunState]:
    async def analyst(state: RunState) -> RunState:
        async with ctx.step("analyst", "Reading the request") as step:
            spec = await agents.analyze(state, ctx)
            for a in spec.assumptions:
                data = {"text": a.text, "reason": a.reason, "overridable": True}
                await ctx.emit(EventType.ASSUMPTION_RECORDED, a.text, "analyst", data)
            step.label = spec.summary
        return {"spec": spec}

    async def researcher(state: RunState) -> RunState:
        async def one(provider: str) -> list[Evidence]:
            node = f"researcher:{provider}"
            async with ctx.step(node, f"Searching the {provider} docs") as step:
                found = await agents.research(provider, state, ctx)
                for e in found:
                    data = {"query": e.question, "hits": [s.model_dump() for s in e.sources]}
                    await ctx.emit(EventType.RETRIEVAL_HITS, e.question, node, data)
                step.label = f"{len(found)} questions answered"
            return found

        providers = [s for s in state.get("systems", []) if s in DOC_PROVIDERS]
        results = await asyncio.gather(*(one(p) for p in providers))
        return {"evidence": [e for found in results for e in found]}

    async def coder(state: RunState) -> RunState:
        attempts = state.get("attempts", [])
        n = len(attempts) + 1
        diagnoses = state.get("diagnoses", [])
        reason = diagnoses[-1].fix if diagnoses else "First version"
        await ctx.emit(
            EventType.ITERATION_STARTED, reason, "coder", {"iteration": n, "reason": reason}
        )
        async with ctx.step("coder", "Writing the code" if n == 1 else "Fixing the code") as step:
            tests = state.get("tests") or await agents.tests(state, ctx)
            files = {p: c for p, c in (await agents.code(state, ctx)).items() if p not in tests}
            # The UI carries files over from the last attempt, so send what differs from
            # it. That includes files a rollback restored.
            shown = {**tests, **attempts[-1].files} if attempts else {}
            changed = {p: c for p, c in {**files, **tests}.items() if shown.get(p) != c}
            for path, content in changed.items():
                data = {"iteration": n, "path": path, "content": content}
                await ctx.emit(EventType.CODE_DELTA, f"Wrote {path}", "coder", data)
            step.label = f"{len(changed)} files written"
        return {"tests": tests, "files": files}

    async def validator(state: RunState) -> RunState:
        attempts, files = state.get("attempts", []), state.get("files", {})
        n = len(attempts) + 1

        async def on_result(r: CheckResult) -> None:
            label = f"{r.check} {r.status}: {r.summary}"
            await ctx.emit(EventType.CHECK_RESULT, label, "validator", r.event_data(n))

        async with ctx.step("validator", "Running the checks") as step:
            report = await validate(Workspace({**files, **state.get("tests", {})}), on_result)
            step.ok = report.passed
            step.label = f"{report.score} of {len(report.results)} checks passed"
        attempt = Attempt(
            iteration=n,
            files=files,
            checks=[
                CheckOutcome(
                    check=r.check.value, status=r.status.value, summary=r.summary, output=r.output
                )
                for r in report.results
            ],
            fingerprints=sorted({f.fingerprint for f in report.failures}),
            passed=report.passed,
            score=report.score,
        )
        # A fix that made things worse is rolled back: the next one starts from the best.
        best = best_attempt([*attempts, attempt])
        return {"attempts": [attempt], "files": best.files if best else files}

    async def diagnostician(state: RunState) -> RunState:
        async with ctx.step("diagnostician", "Finding the cause") as step:
            diagnosis = await agents.diagnose(state, ctx)
            data = {"lesson": diagnosis.lesson, "provider": ""}
            await ctx.emit(EventType.LESSON_LEARNED, diagnosis.lesson, "diagnostician", data)
            step.label = diagnosis.root_cause
        return {"diagnoses": [diagnosis]}

    def after_validator(state: RunState) -> str:
        attempts = state.get("attempts", [])
        if attempts[-1].passed or should_stop(attempts, max_fixes):
            return END
        return "diagnostician"

    def after_diagnostician(state: RunState) -> str:
        return END if state.get("diagnoses", [])[-1].route == "stop" else "coder"

    graph = StateGraph(RunState)
    graph.add_node("analyst", analyst)
    graph.add_node("researcher", researcher)
    graph.add_node("coder", coder)
    graph.add_node("validator", validator)
    graph.add_node("diagnostician", diagnostician)
    graph.add_edge(START, "analyst")
    graph.add_edge("analyst", "researcher")
    graph.add_edge("researcher", "coder")
    graph.add_edge("coder", "validator")
    graph.add_conditional_edges("validator", after_validator, ["diagnostician", END])
    graph.add_conditional_edges("diagnostician", after_diagnostician, ["coder", END])
    return graph.compile(checkpointer=checkpointer)
