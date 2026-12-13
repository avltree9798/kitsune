"""Job batches (``Bus.batch([...])``), with progress held in the cache so any worker can update them atomically."""

from __future__ import annotations

import inspect
import uuid
from typing import Any

from kitsune.queue.job import Job, PendingDispatch, job_path
from kitsune.support.helpers import import_string
from kitsune.support.taps import Taps


def _app() -> Any:
    from kitsune.foundation.application import Application

    return Application.get_instance()


def _callable_path(cb: Any) -> str:
    if isinstance(cb, str):
        return cb
    if "<locals>" in getattr(cb, "__qualname__", ""):
        raise TypeError("Batch callbacks must be importable (module-level functions or Job classes), not closures.")
    return f"{cb.__module__}:{cb.__qualname__}"


class Batch:
    taps = Taps()          # (batch id, metadata): dispatched batches, for recording tools such as Telescope
    def __init__(self, batch_id: str, meta: dict[str, Any]) -> None:
        self.id, self.meta = batch_id, meta

    @staticmethod
    def _cache() -> Any:
        return _app().make("cache").store()

    @classmethod
    async def find(cls, batch_id: str) -> "Batch | None":
        meta = await cls._cache().get(f"batch:{batch_id}")
        return cls(batch_id, meta) if meta else None

    @property
    def name(self) -> str:
        return self.meta.get("name", "")

    @property
    def total_jobs(self) -> int:
        return self.meta["total"]

    async def _n(self, what: str) -> int:
        return int(await self._cache().get(f"batch:{self.id}:{what}", 0))

    async def pending_jobs(self) -> int:
        return await self._n("pending")

    async def failed_jobs(self) -> int:
        return await self._n("failed")

    async def processed_jobs(self) -> int:
        return self.total_jobs - await self.pending_jobs()

    async def progress(self) -> int:
        return int(100 * await self.processed_jobs() / self.total_jobs) if self.total_jobs else 100

    async def cancelled(self) -> bool:
        return bool(await self._cache().get(f"batch:{self.id}:cancelled", False))

    async def cancel(self) -> None:
        await self._cache().forever(f"batch:{self.id}:cancelled", True)

    async def finished(self) -> bool:
        return await self.pending_jobs() == 0 or (await self.cancelled() and await self.pending_jobs() == 0)

    async def _run(self, which: str) -> None:
        for path in self.meta.get(which, []):
            target = import_string(path)
            if inspect.isclass(target) and issubclass(target, Job):
                await target.dispatch(self.id)
            else:
                out = target(self)
                if inspect.isawaitable(out):
                    await out

    async def job_succeeded(self) -> None:
        pending = await self._cache().decrement(f"batch:{self.id}:pending")
        if pending == 0:
            if await self.failed_jobs() == 0 or self.meta.get("allow_failures"):
                await self._run("then")
            await self._run("finally")

    async def job_failed(self) -> None:
        cache = self._cache()
        first = await cache.increment(f"batch:{self.id}:failed") == 1
        pending = await cache.decrement(f"batch:{self.id}:pending")
        if not self.meta.get("allow_failures"):
            await self.cancel()
        if first:
            await self._run("catch")
        if pending == 0:
            await self._run("finally")


class PendingBatch:
    def __init__(self, jobs: list[Job]) -> None:
        self.jobs = list(jobs)
        self.meta: dict[str, Any] = {"name": "", "then": [], "catch": [], "finally": [], "allow_failures": False}
        self._queue: str | None = None
        self._connection: str | None = None

    def name(self, name: str) -> "PendingBatch":
        self.meta["name"] = name
        return self

    def then(self, callback: Any) -> "PendingBatch":
        self.meta["then"].append(_callable_path(callback))
        return self

    def catch(self, callback: Any) -> "PendingBatch":
        self.meta["catch"].append(_callable_path(callback))
        return self

    def finally_(self, callback: Any) -> "PendingBatch":
        self.meta["finally"].append(_callable_path(callback))
        return self

    def allow_failures(self, allow: bool = True) -> "PendingBatch":
        self.meta["allow_failures"] = allow
        return self

    def on_queue(self, queue: str) -> "PendingBatch":
        self._queue = queue
        return self

    def on_connection(self, connection: str) -> "PendingBatch":
        self._connection = connection
        return self

    async def dispatch(self) -> Batch:
        batch_id = uuid.uuid4().hex
        meta = {**self.meta, "total": len(self.jobs), "jobs": [job_path(j) for j in self.jobs]}
        cache = _app().make("cache").store()
        await cache.forever(f"batch:{batch_id}", meta)
        await cache.forever(f"batch:{batch_id}:pending", len(self.jobs))
        for job in self.jobs:
            job.batch_id = batch_id
            await PendingDispatch(job).on_queue(self._queue or job.queue or "default").on_connection(self._connection or job.connection or "")._dispatch()
        if Batch.taps:
            await Batch.taps.emit(batch_id, meta)
        return Batch(batch_id, meta)
