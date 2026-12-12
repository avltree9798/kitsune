from __future__ import annotations

from typing import Any


class _QueueEvent:
    def __init__(self, connection: str, payload: dict[str, Any], job: Any = None, exception: BaseException | None = None) -> None:
        self.connection, self.payload, self.job, self.exception = connection, payload, job, exception


class JobQueued(_QueueEvent):
    pass


class JobProcessing(_QueueEvent):
    pass


class JobProcessed(_QueueEvent):
    pass


class JobFailed(_QueueEvent):
    pass


class JobExceptionOccurred(_QueueEvent):
    pass
