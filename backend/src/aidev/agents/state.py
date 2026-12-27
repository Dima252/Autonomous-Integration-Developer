"""The blackboard: everything the agents share, as typed values (agent-architecture.md §4).
It is checkpointed after every step, so a run can continue in another process."""

import operator
from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel


class Assumption(BaseModel):
    text: str
    reason: str


class Spec(BaseModel):
    summary: str
    assumptions: list[Assumption] = []


class Source(BaseModel):
    title: str
    url: str | None
    breadcrumb: str
    provider: str
    doc_type: str


class Evidence(BaseModel):
    provider: str
    question: str
    answer: str
    sources: list[Source] = []


class CheckOutcome(BaseModel):
    check: str
    status: str
    summary: str
    output: str = ""


class Attempt(BaseModel):
    """One version of the code and what the validator said about it."""

    iteration: int
    files: dict[str, str]  # the coder's files, without the locked tests
    checks: list[CheckOutcome]
    fingerprints: list[str] = []  # of its failures (validation.models.Failure)
    passed: bool
    score: int  # checks passed

    @property
    def failed(self) -> list[CheckOutcome]:
        return [c for c in self.checks if c.status == "fail"]


class Diagnosis(BaseModel):
    root_cause: str
    fix: str  # what the coder should change
    lesson: str
    route: Literal["fix", "stop"] = "fix"


class RunState(TypedDict, total=False):
    request: str
    systems: list[str]
    spec: Spec
    evidence: list[Evidence]
    tests: dict[str, str]  # locked: the coder can't change them (ADR 007)
    files: dict[str, str]  # the code the next attempt starts from
    attempts: Annotated[list[Attempt], operator.add]
    diagnoses: Annotated[list[Diagnosis], operator.add]


def best_attempt(attempts: list[Attempt]) -> Attempt | None:
    """The one that passed the most checks; the later one on a tie."""
    return max(attempts, key=lambda a: (a.score, a.iteration), default=None)
