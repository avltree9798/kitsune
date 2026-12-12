"""The worker: reserves jobs, runs them, and applies the retry / backoff / failure rules."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Awaitable, Callable

from pyloquent.exceptions import ModelNotFoundException

from kitsune.queue.drivers import Reserved
from kitsune.queue.events import JobExceptionOccurred, JobFailed, JobProcessed, JobProcessing
from kitsune.queue.job import FailJob, Job, ReleaseJob, deserialise_job
from kitsune.support.context import Context
from kitsune.support.helpers import import_string


class MaxAttemptsExceeded(Exception):
    pass


class JobRunner:
    """Runs one job through its middleware, with its timeout."""

    async def run(self, job: Job) -> Any:
        async def core(j: Job) -> Any:
            return await j.handle()

        nxt: Callable[[Job], Awaitable[Any]] = core
        for mw in reversed(job.middleware()):
            nxt = self._wrap(mw, nxt)
        if job.timeout:
            return await asyncio.wait_for(nxt(job), job.timeout)
        return await nxt(job)

    @staticmethod
    def _wrap(mw: Any, inner: Callable[[Job], Awaitable[Any]]) -> Callable[[Job], Awaitable[Any]]:
        async def layer(j: Job) -> Any:
            return await mw.handle(j, inner)

        return layer


class QueueConnectionError(RuntimeError):
    pass


def backoff_for(backoff: Any, attempts: int) -> int:
    if isinstance(backoff, (list, tuple)):
        return int(backoff[min(attempts - 1, len(backoff) - 1)]) if backoff else 0
    return int(backoff or 0)


class Worker:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.manager = app.make("queue")
        self.started_at = time.time()
        self.processed = 0

    async def _emit(self, event: Any) -> None:
        if self.app.bound("events"):
            await self.app.make("events").dispatch(event)

    async def should_restart(self) -> bool:
        stamp = await self.app.make("cache").store().get("queue:restart")
        return stamp is not None and float(stamp) > self.started_at

    async def run(self, connection: str | None = None, queues: list[str] | None = None, sleep: float = 3, max_jobs: int | None = None,
                  max_time: float | None = None, stop_when_empty: bool = False, tries: int | None = None) -> int:
        """Process jobs until told to stop; returns how many were processed."""
        name = connection or self.manager.default_connection()
        driver = self.manager.connection(name)
        from kitsune.queue.manager import SyncDriver

        if isinstance(driver, SyncDriver):
            raise QueueConnectionError(f"The [{name}] queue connection runs jobs immediately, so there is nothing to work. Use the database, redis or memory driver.")
        queues = queues or [self.manager.default_queue(name)]
        began = time.monotonic()
        while True:
            reserved, queue = None, None
            for q in queues:
                reserved = await driver.pop(q)
                if reserved is not None:
                    queue = q
                    break
            if reserved is not None:
                await self.process(driver, name, queue, reserved, tries)  # type: ignore[arg-type]
                self.processed += 1
            elif stop_when_empty:
                break
            else:
                await asyncio.sleep(sleep)
            if max_jobs is not None and self.processed >= max_jobs:
                break
            if max_time is not None and time.monotonic() - began >= max_time:
                break
            if await self.should_restart():
                break
        return self.processed

    async def process(self, driver: Any, connection: str, queue: str, reserved: Reserved, tries_override: int | None = None) -> None:
        payload = reserved.payload
        try:
            job = await deserialise_job(payload)
        except ModelNotFoundException as exc:
            # the job could not be built, so read the flag from its *class*
            if getattr(import_string(payload["job"]), "delete_when_missing_models", False):
                await driver.delete(queue, reserved)
                await self._finish_unique(payload)
            else:
                await self._fail(driver, connection, queue, reserved, None, exc)
            return
        except Exception as exc:
            await self._fail(driver, connection, queue, reserved, None, exc)
            return
        job.job_id, job.attempts = payload["id"], reserved.attempts
        Context.hydrate(payload.get("context"))                          # what was in Context when the job was queued travels with it
        max_tries = tries_override if tries_override is not None else int(payload.get("tries", 1))
        await self._emit(JobProcessing(connection, payload, job))
        try:
            await JobRunner().run(job)
        except ReleaseJob as r:
            if max_tries and reserved.attempts >= max_tries:
                await self._fail(driver, connection, queue, reserved, job, MaxAttemptsExceeded(f"{type(job).__name__} has been attempted too many times."))
            else:
                await driver.release(queue, reserved, r.delay)
        except FailJob as f:
            await self._fail(driver, connection, queue, reserved, job, f.exception or f)
        except ModelNotFoundException as exc:
            if job.delete_when_missing_models:
                await driver.delete(queue, reserved)
                await self._finish_unique(payload)
            else:
                await self._fail(driver, connection, queue, reserved, job, exc)
        except (Exception, asyncio.TimeoutError) as exc:
            await self._emit(JobExceptionOccurred(connection, payload, job, exc))
            if max_tries and reserved.attempts >= max_tries:
                await self._fail(driver, connection, queue, reserved, job, exc)
            else:
                await driver.release(queue, reserved, backoff_for(payload.get("backoff"), reserved.attempts))
        else:
            await driver.delete(queue, reserved)
            await self._emit(JobProcessed(connection, payload, job))
            await self._succeeded(connection, queue, job, payload)

    async def _succeeded(self, connection: str, queue: str, job: Job, payload: dict[str, Any]) -> None:
        await self._finish_unique(payload)
        batch_id = getattr(job, "batch_id", None)
        if batch_id:
            from kitsune.queue.batch import Batch

            batch = await Batch.find(batch_id)
            if batch:
                await batch.job_succeeded()
        chain = payload.get("chain") or []
        if chain:
            nxt = {"id": uuid.uuid4().hex, **chain[0], "attempts": 0, "tries": 1, "backoff": 0, "timeout": None, "queue": queue, "chain": chain[1:], "unique": None}
            await self.manager.push_payload(nxt, connection, queue)

    async def _fail(self, driver: Any, connection: str, queue: str, reserved: Reserved, job: Job | None, exc: BaseException) -> None:
        payload = reserved.payload
        if job is not None:
            try:
                await job.failed(exc)
            except Exception:                    # a broken failed() hook must not stop the failure being recorded
                pass
        await self.manager.failed.log(connection, queue, payload, exc)
        await driver.delete(queue, reserved)
        await self._emit(JobFailed(connection, payload, job, exc))
        await self._finish_unique(payload)
        batch_id = getattr(job, "batch_id", None) if job is not None else None
        if batch_id:
            from kitsune.queue.batch import Batch

            batch = await Batch.find(batch_id)
            if batch:
                await batch.job_failed()

    async def _finish_unique(self, payload: dict[str, Any]) -> None:
        if payload.get("unique"):
            await self.app.make("cache").store().forget(payload["unique"])
