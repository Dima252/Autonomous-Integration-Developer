"""LangGraph's Postgres checkpointer, usable from any asyncio event loop.

LangGraph's own async saver needs psycopg's async mode, which can't run on Windows'
default (Proactor) loop. The sandbox needs that loop to start `docker` processes. So this
runs the sync saver in threads, which works on both."""

import asyncio
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from aidev.agents import state

# The only types a checkpoint may rebuild; anything else in one is refused.
STATE_TYPES = [
    (state.__name__, t.__name__)
    for t in (
        state.Assumption,
        state.Spec,
        state.Source,
        state.Evidence,
        state.CheckOutcome,
        state.Attempt,
        state.Diagnosis,
    )
]


def serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=STATE_TYPES)


class ThreadedPostgresSaver(PostgresSaver):
    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        def fetch() -> list[CheckpointTuple]:
            return list(self.list(config, filter=filter, before=before, limit=limit))

        for item in await asyncio.to_thread(fetch):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)


@contextmanager
def open_checkpointer(database_url: str) -> Iterator[ThreadedPostgresSaver]:
    """Creates LangGraph's tables on first use. They're its own, not Alembic's."""
    url = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    kwargs = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
    with ConnectionPool(
        url, min_size=1, max_size=4, kwargs=kwargs, check=ConnectionPool.check_connection
    ) as pool:
        saver = ThreadedPostgresSaver(pool, serde=serializer())  # pyright: ignore[reportArgumentType]
        saver.setup()
        yield saver
