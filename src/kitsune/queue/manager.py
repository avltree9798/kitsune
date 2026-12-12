"""QueueManager: builds payloads, picks the connection's driver, runs jobs inline for the ``sync`` driver."""

from __future__ import annotations

import uuid
from typing import Any

from kitsune.queue.drivers import BeanstalkdDriver, DatabaseDriver, Driver, MemoryDriver, RedisDriver, SqsDriver, _delay_seconds
from kitsune.queue.events import JobQueued
from kitsune.queue.failed import FailedJobProvider
from kitsune.queue.job import Job, deserialise_job, job_path, serialise_job
from kitsune.queue.fake import QueueFake
from kitsune.support.context import Context


class SyncDriver(Driver):
    """Marker: jobs run immediately in the caller's task (exceptions propagate, there are no retries)."""


class QueueManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._drivers: dict[str, Driver] = {}

    # -- configuration --------------------------------------------------------------------------------------------------
    @property
    def config(self) -> dict[str, Any]:
        return self.app.make("config").get("queue", {})

    def default_connection(self) -> str:
        return self.config.get("default", "sync")

    def connection(self, name: str | None = None) -> Driver:
        name = name or self.default_connection()
        if name not in self._drivers:
            cfg = self.config.get("connections", {}).get(name)
            if cfg is None:
                raise KeyError(f"Queue connection [{name}] is not defined.")
            self._drivers[name] = self._build(cfg)
        return self._drivers[name]

    def _build(self, cfg: dict[str, Any]) -> Driver:
        driver = cfg.get("driver")
        retry = int(cfg.get("retry_after", 90))
        if driver == "sync":
            return SyncDriver()
        if driver == "memory":
            return MemoryDriver(retry)
        if driver == "database":
            return DatabaseDriver(self.app.make("db"), cfg.get("table", "jobs"), cfg.get("database"), retry)
        if driver == "redis":
            return RedisDriver(**{k: v for k, v in cfg.items() if k in ("host", "port", "db", "password", "prefix")}, retry_after=retry)
        if driver == "sqs":
            return SqsDriver(cfg, retry)
        if driver == "beanstalkd":
            return BeanstalkdDriver(cfg.get("host", "127.0.0.1"), int(cfg.get("port", 11300)), retry)
        raise ValueError(f"Unsupported queue driver [{driver}].")

    def default_queue(self, connection: str | None = None) -> str:
        return self.config.get("connections", {}).get(connection or self.default_connection(), {}).get("queue", "default")

    @property
    def failed(self) -> FailedJobProvider:
        cfg = self.config.get("failed", {})
        return FailedJobProvider(self.app.make("db"), cfg.get("table", "failed_jobs"), cfg.get("database"))

    # -- dispatching ----------------------------------------------------------------------------------------------------------
    def build_payload(self, job: Job, queue: str, chain: list[Job] | None = None) -> dict[str, Any]:
        payload = {"id": uuid.uuid4().hex, **serialise_job(job), "attempts": 0, "tries": job.tries, "backoff": job.backoff,
                   "timeout": job.timeout, "queue": queue, "chain": [serialise_job(j) for j in (chain or [])], "unique": None,
                   "context": Context.dehydrate()}
        return payload

    async def push(self, job: Job, queue: str | None = None, connection: str | None = None, delay: Any = None, chain: list[Job] | None = None) -> str | None:
        name = connection or job.connection or self.default_connection()
        queue = queue or job.queue or self.default_queue(name)
        driver = self.connection(name)
        payload = self.build_payload(job, queue, chain)

        if job.unique_for:
            key = f"unique:{job_path(job)}:{job.unique_id()}"
            if not await self.app.make("cache").store().add(key, 1, job.unique_for):
                return None                                         # an identical job is already queued
            payload["unique"] = key
        if isinstance(driver, SyncDriver):
            await self.run_payload(payload)
            return payload["id"]
        job_id = await driver.push(queue, payload, _delay_seconds(delay))
        await self._emit(JobQueued(name, payload, job))
        return job_id

    async def push_payload(self, payload: dict[str, Any], connection: str, queue: str, delay: int = 0) -> str:
        """Re-queue an already-serialised payload (chains, retries)."""
        driver = self.connection(connection)
        if isinstance(driver, SyncDriver):
            await self.run_payload(payload)
            return payload["id"]
        return await driver.push(queue, payload, delay)

    async def run_now(self, job: Job) -> Any:
        """``dispatch_sync``: run inline, whatever the configured connection."""
        job.attempts = 1
        from kitsune.queue.worker import JobRunner

        return await JobRunner().run(job)

    async def run_payload(self, payload: dict[str, Any]) -> None:
        """Run a payload inline, then its chain (the ``sync`` driver: failures propagate to the caller)."""
        from kitsune.queue.worker import JobRunner

        job = await deserialise_job(payload)
        job.job_id, job.attempts = payload["id"], 1
        try:
            await JobRunner().run(job)
        finally:
            if payload.get("unique"):
                await self.app.make("cache").store().forget(payload["unique"])
        chain = payload.get("chain") or []
        if chain:
            await self.run_payload({"id": uuid.uuid4().hex, **chain[0], "attempts": 0, "tries": 1, "backoff": 0, "timeout": None,
                                    "queue": payload["queue"], "chain": chain[1:], "unique": None})

    async def size(self, queue: str | None = None, connection: str | None = None) -> int:
        return await self.connection(connection).size(queue or self.default_queue(connection))

    async def clear(self, queue: str | None = None, connection: str | None = None) -> int:
        return await self.connection(connection).clear(queue or self.default_queue(connection))

    async def _emit(self, event: Any) -> None:
        await self.app.make("events").dispatch(event)

    def fake(self) -> QueueFake:
        fake = QueueFake()
        self.app.instance("queue", fake)
        return fake

    async def close(self) -> None:
        for d in self._drivers.values():
            if hasattr(d, "close"):
                await d.close()
