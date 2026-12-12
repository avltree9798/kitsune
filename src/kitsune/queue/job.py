"""Jobs: serialisable units of work, pushed to a queue and run by a worker."""

from __future__ import annotations

import datetime as _dt
import decimal
import inspect
import uuid
from typing import Any

from kitsune.support.helpers import import_string

_RESERVED = {"job_id", "attempts", "pending_chain"}


class ReleaseJob(Exception):
    """Raised by :meth:`Job.release`: put the job back on the queue after ``delay`` seconds."""

    def __init__(self, delay: int = 0) -> None:
        super().__init__(f"released after {delay}s")
        self.delay = delay


class FailJob(Exception):
    """Raised by :meth:`Job.fail`: fail the job immediately without further retries."""

    def __init__(self, exception: BaseException | None = None) -> None:
        super().__init__(str(exception) if exception else "failed")
        self.exception = exception


class JobSerialisationError(TypeError):
    pass


class Job:
    """Subclass, store what you need in ``__init__`` (JSON-friendly values and models), implement ``handle``::

        class SendWelcome(Job):
            tries = 3
            backoff = [10, 60]
            def __init__(self, user): self.user = user
            async def handle(self): ...

        await SendWelcome.dispatch(user)
    """

    queue: str | None = None
    connection: str | None = None
    tries: int = 1
    timeout: float | None = None
    backoff: int | list[int] = 0
    delete_when_missing_models: bool = False
    unique_for: int | None = None          # seconds; set (and optionally define unique_id) to make the job unique

    # populated by the worker
    job_id: str | None = None
    attempts: int = 0

    async def handle(self) -> Any:        # pragma: no cover - overridden
        raise NotImplementedError

    async def failed(self, exception: BaseException) -> None:
        """Called once, after the final attempt failed."""

    def middleware(self) -> list[Any]:
        return []

    def unique_id(self) -> str:
        return ""

    # -- control flow inside handle() -----------------------------------------------------------------------------
    def release(self, delay: int = 0) -> None:
        raise ReleaseJob(delay)

    def fail(self, exception: BaseException | None = None) -> None:
        raise FailJob(exception)

    # -- dispatching --------------------------------------------------------------------------------------------------
    @classmethod
    def dispatch(cls, *args: Any, **kwargs: Any) -> "PendingDispatch":
        return PendingDispatch(cls(*args, **kwargs))

    @classmethod
    def dispatch_if(cls, condition: Any, *args: Any, **kwargs: Any) -> "PendingDispatch":
        return PendingDispatch(cls(*args, **kwargs), enabled=bool(condition))

    @classmethod
    def dispatch_unless(cls, condition: Any, *args: Any, **kwargs: Any) -> "PendingDispatch":
        return PendingDispatch(cls(*args, **kwargs), enabled=not condition)

    @classmethod
    async def dispatch_sync(cls, *args: Any, **kwargs: Any) -> Any:
        from kitsune.foundation.application import Application

        return await Application.get_instance().make("queue").run_now(cls(*args, **kwargs))

    @classmethod
    def with_chain(cls, jobs: list["Job"]) -> "PendingChain":
        return PendingChain(jobs)


class PendingDispatch:
    """Awaitable builder returned by ``Job.dispatch``: ``await Job.dispatch(x).on_queue("high").delay(60)``."""

    def __init__(self, job: Job, enabled: bool = True) -> None:
        self.job = job
        self.enabled = enabled
        self._connection = job.connection
        self._queue = job.queue
        self._delay: Any = None
        self._chain: list[Job] = []

    def on_queue(self, queue: str) -> "PendingDispatch":
        self._queue = queue
        return self

    def on_connection(self, connection: str) -> "PendingDispatch":
        self._connection = connection
        return self

    def delay(self, delay: Any) -> "PendingDispatch":
        self._delay = delay
        return self

    def chain(self, jobs: list[Job]) -> "PendingDispatch":
        self._chain = list(jobs)
        return self

    def __await__(self) -> Any:
        return self._dispatch().__await__()

    def after_response(self) -> None:
        """Queue the job only once the response has been sent (inside a request); outside one this raises."""
        from kitsune.http.context import defer

        defer(self._dispatch)

    async def _dispatch(self) -> str | None:
        if not self.enabled:
            return None
        from kitsune.foundation.application import Application

        manager = Application.get_instance().make("queue")
        return await manager.push(self.job, queue=self._queue, connection=self._connection, delay=self._delay, chain=self._chain)


class PendingChain:
    """``await Job.with_chain([B(), C()]).dispatch(A())``: run A, then B, then C; a failure stops the chain."""

    def __init__(self, rest: list[Job]) -> None:
        self.rest = rest

    def dispatch(self, first: Job) -> PendingDispatch:
        return PendingDispatch(first).chain(self.rest)


# ---------------------------------------------------------------------------------------------------------------------
# Serialisation: JSON only. Models travel as (class, key) and are re-fetched when the job runs.
def _encode(value: Any) -> Any:
    from pyloquent import Model

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Model):
        return {"__model__": f"{type(value).__module__}:{type(value).__qualname__}", "key": value.get_key()}
    if isinstance(value, _dt.datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, _dt.date):
        return {"__date__": value.isoformat()}
    if isinstance(value, decimal.Decimal):
        return {"__decimal__": str(value)}
    if isinstance(value, uuid.UUID):
        return {"__uuid__": str(value)}
    if isinstance(value, (list, tuple, set)):
        return [_encode(v) for v in value]
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise JobSerialisationError("Job dictionaries must have string keys.")
        return {k: _encode(v) for k, v in value.items()}
    raise JobSerialisationError(f"Cannot serialise a job property of type {type(value).__name__}; pass ids or JSON-friendly values.")


async def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [await _decode(v) for v in value]
    if isinstance(value, dict):
        if "__model__" in value:
            from pyloquent import Model
            from pyloquent.exceptions import ModelNotFoundException

            cls = import_string(value["__model__"])
            if not (inspect.isclass(cls) and issubclass(cls, Model)):
                raise JobSerialisationError("Refusing to load a non-model class from a job payload.")
            found = await cls.find(value["key"])
            if found is None:
                raise ModelNotFoundException(cls, value["key"])
            return found
        if "__datetime__" in value:
            return _dt.datetime.fromisoformat(value["__datetime__"])
        if "__date__" in value:
            return _dt.date.fromisoformat(value["__date__"])
        if "__decimal__" in value:
            return decimal.Decimal(value["__decimal__"])
        if "__uuid__" in value:
            return uuid.UUID(value["__uuid__"])
        return {k: await _decode(v) for k, v in value.items()}
    return value


def job_path(job: Job | type[Job]) -> str:
    cls = job if inspect.isclass(job) else type(job)
    if "<locals>" in cls.__qualname__:
        raise JobSerialisationError(f"Job class {cls.__qualname__} is defined inside a function and cannot be queued; move it to module level.")
    return f"{cls.__module__}:{cls.__qualname__}"


def serialise_job(job: Job) -> dict[str, Any]:
    props = {k: v for k, v in vars(job).items() if not k.startswith("_") and k not in _RESERVED}
    return {"job": job_path(job), "data": _encode(props)}


async def deserialise_job(payload: dict[str, Any]) -> Job:
    cls = import_string(payload["job"])
    if not (inspect.isclass(cls) and issubclass(cls, Job)):
        raise JobSerialisationError(f"Refusing to run [{payload['job']}]: it is not a Job subclass.")
    job = cls.__new__(cls)                      # bypass __init__: state is restored directly
    for k, v in (await _decode(payload["data"])).items():
        setattr(job, k, v)
    return job
