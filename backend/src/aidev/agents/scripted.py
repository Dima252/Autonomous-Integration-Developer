"""Agents that follow a script: a fixed Stripe to Slack run with one mistake and its fix.
Everything around them is real (queue, graph, events, sandbox), so they exercise the
engine at no LLM cost."""

from pathlib import Path

from aidev.agents.base import RunContext
from aidev.agents.state import Assumption, Diagnosis, Evidence, RunState, Spec
from aidev.validation.cases import apply, load_cases
from aidev.validation.workspace import Workspace

MISTAKE = "invented-sdk-method"  # a case in corpus/validation/cases.toml


class ScriptedAgents:
    def __init__(self, corpus_dir: Path) -> None:
        root = corpus_dir / "validation"
        base = Workspace.from_dir(root / "base").files
        self._tests = {p: c for p, c in base.items() if p.startswith("tests/")}
        self._good = {p: c for p, c in base.items() if p not in self._tests}
        case = next(c for c in load_cases(root / "cases.toml") if c.name == MISTAKE)
        self._bad = apply(dict(self._good), case)

    async def analyze(self, state: RunState, ctx: RunContext) -> Spec:
        return Spec(
            summary="Stripe billing webhook that alerts Slack for VIP customers (scripted run)",
            assumptions=[
                Assumption(
                    text="A VIP is a Stripe customer with metadata vip=true",
                    reason="This is a scripted run, so the request isn't read",
                )
            ],
        )

    async def research(self, provider: str, state: RunState, ctx: RunContext) -> list[Evidence]:
        return []

    async def tests(self, state: RunState, ctx: RunContext) -> dict[str, str]:
        return self._tests

    async def code(self, state: RunState, ctx: RunContext) -> dict[str, str]:
        return self._good if state.get("diagnoses") else self._bad

    async def diagnose(self, state: RunState, ctx: RunContext) -> Diagnosis:
        return Diagnosis(
            root_cause="stripe.Webhook has no method verify_and_parse",
            fix="Verify the signature with stripe.Webhook.construct_event",
            lesson="stripe-python verifies webhooks with stripe.Webhook.construct_event",
        )
