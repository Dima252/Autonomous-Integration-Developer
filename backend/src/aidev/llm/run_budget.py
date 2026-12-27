"""One integration run's view of the LLM: every call is billed to the run and checked
against the run's own budget.

The spend is summed from the usage ledger, not counted in memory, so it survives a
worker restart and includes calls whose step never finished."""

from collections.abc import AsyncGenerator
from dataclasses import replace
from uuid import UUID

from pydantic import BaseModel

from aidev.llm.client import LLMClient
from aidev.llm.meter import UsageLedger
from aidev.llm.types import Completion, LLMRequest, RunBudgetExceededError, StreamChunk


class RunLLM:
    def __init__(self, inner: LLMClient, ledger: UsageLedger, run_id: UUID, usd_cap: float) -> None:
        self.inner = inner
        self.ledger = ledger
        self.run_id = run_id
        self.usd_cap = usd_cap
        self.provider = inner.provider

    async def _bill(self, request: LLMRequest) -> LLMRequest:
        spent = await self.ledger.run_cost(self.run_id)
        if spent >= self.usd_cap:
            raise RunBudgetExceededError(
                f"run budget spent: ${spent:.2f} of ${self.usd_cap:.2f} (RUN_USD_CAP)"
            )
        return replace(request, run_id=self.run_id)

    async def complete(self, request: LLMRequest) -> Completion:
        return await self.inner.complete(await self._bill(request))

    async def stream(self, request: LLMRequest) -> AsyncGenerator[StreamChunk]:
        async for chunk in self.inner.stream(await self._bill(request)):
            yield chunk

    async def parse[T: BaseModel](
        self, request: LLMRequest, schema: type[T]
    ) -> tuple[T, Completion]:
        return await self.inner.parse(await self._bill(request), schema)
