"""The run queue: rows of the `runs` table, claimed with `FOR UPDATE SKIP LOCKED`.

A worker holds a run under a lease that it keeps renewing. If the worker dies, the lease
runs out and another worker takes the run over from its last checkpoint. Every write
checks that the worker still holds the run, so one that lost it can't change it."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from aidev.chat.store import RunStatus
from aidev.chat.tables import runs


@dataclass(frozen=True)
class ClaimedRun:
    id: UUID
    request: str
    systems: tuple[str, ...]
    attempts: int  # workers that have started it, this one included
    created_at: datetime


class RunQueue(Protocol):
    async def claim(self, worker: str, lease_s: float) -> ClaimedRun | None: ...

    async def renew(self, run_id: UUID, worker: str, lease_s: float) -> bool: ...

    async def finish(self, run_id: UUID, worker: str, status: RunStatus) -> bool: ...

    async def release(self, run_id: UUID, worker: str) -> None: ...


class PostgresRunQueue:
    def __init__(self, engine: AsyncEngine, only: UUID | None = None) -> None:
        self.engine = engine
        self.only = only  # take this run and no other (tests)

    async def claim(self, worker: str, lease_s: float) -> ClaimedRun | None:
        """The oldest run that is waiting, or whose worker stopped renewing its lease."""
        r = runs.c
        waiting = or_(
            r.status == RunStatus.QUEUED,
            and_(r.status == RunStatus.RUNNING, r.lease_until < func.now()),
        )
        pick = select(r.id).where(waiting)
        if self.only is not None:
            pick = pick.where(r.id == self.only)
        pick = pick.order_by(r.created_at).limit(1).with_for_update(skip_locked=True)
        stmt = (
            update(runs)
            .where(r.id == pick.scalar_subquery())
            .values(
                status=RunStatus.RUNNING,
                worker=worker,
                lease_until=func.now() + timedelta(seconds=lease_s),
                attempts=r.attempts + 1,
                updated_at=func.now(),
            )
            .returning(r.id, r.request, r.systems, r.attempts, r.created_at)
        )
        async with self.engine.begin() as conn:
            row = (await conn.execute(stmt)).one_or_none()
        if row is None:
            return None
        return ClaimedRun(row.id, row.request, tuple(row.systems), row.attempts, row.created_at)

    async def _update(self, run_id: UUID, holder: str, **values: Any) -> bool:
        r = runs.c
        stmt = (
            update(runs)
            .where(r.id == run_id, r.worker == holder, r.status == RunStatus.RUNNING)
            .values(updated_at=func.now(), **values)
        )
        async with self.engine.begin() as conn:
            return (await conn.execute(stmt)).rowcount == 1

    async def renew(self, run_id: UUID, worker: str, lease_s: float) -> bool:
        """False when the run now belongs to another worker."""
        until = func.now() + timedelta(seconds=lease_s)
        return await self._update(run_id, worker, lease_until=until)

    async def finish(self, run_id: UUID, worker: str, status: RunStatus) -> bool:
        return await self._update(run_id, worker, status=status, worker=None, lease_until=None)

    async def release(self, run_id: UUID, worker: str) -> None:
        """Hands the run back on a clean shutdown, which doesn't count as an attempt."""
        await self._update(
            run_id,
            worker,
            status=RunStatus.QUEUED,
            worker=None,
            lease_until=None,
            attempts=runs.c.attempts - 1,
        )
