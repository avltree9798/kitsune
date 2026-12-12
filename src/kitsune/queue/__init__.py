from __future__ import annotations

from typing import Any

from kitsune.foundation.provider import ServiceProvider
from kitsune.queue.batch import Batch, PendingBatch
from kitsune.queue.fake import QueueFake
from kitsune.queue.job import FailJob, Job, JobSerialisationError, PendingChain, PendingDispatch, ReleaseJob
from kitsune.queue.manager import QueueManager
from kitsune.queue.middleware import RateLimited, Skip, ThrottlesExceptions, WithoutOverlapping
from kitsune.queue.worker import Worker


class BusDispatcher:
    """The ``Bus`` facade root: chains and batches."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def batch(self, jobs: list[Job]) -> PendingBatch:
        return PendingBatch(jobs)

    def chain(self, jobs: list[Job]) -> PendingDispatch:
        return PendingDispatch(jobs[0]).chain(jobs[1:])

    async def find_batch(self, batch_id: str) -> Batch | None:
        return await Batch.find(batch_id)

    def fake(self) -> QueueFake:
        return self.app.make("queue").fake()


class QueueServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("queue", lambda c: QueueManager(c))
        self.app.alias("queue", QueueManager)
        self.app.singleton("bus", lambda c: BusDispatcher(c))

    async def shutdown(self) -> None:
        if self.app.bound("queue") and isinstance(self.app.make("queue"), QueueManager):
            await self.app.make("queue").close()


__all__ = [
    "Batch", "BusDispatcher", "FailJob", "Job", "JobSerialisationError", "PendingBatch", "PendingChain", "PendingDispatch",
    "QueueFake", "QueueManager", "QueueServiceProvider", "RateLimited", "ReleaseJob", "Skip", "ThrottlesExceptions", "Worker",
    "WithoutOverlapping",
]
