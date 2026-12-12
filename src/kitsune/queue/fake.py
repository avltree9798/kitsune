"""``Queue.fake()``: records pushes instead of queueing them."""

from __future__ import annotations

from typing import Any, Callable

from kitsune.queue.job import Job


class QueueFake:
    def __init__(self) -> None:
        self.pushed: list[dict[str, Any]] = []

    def fake(self) -> "QueueFake":
        return self

    async def push(self, job: Job, queue: str | None = None, connection: str | None = None, delay: Any = None, chain: Any = None) -> str:
        self.pushed.append({"job": job, "queue": queue or job.queue or "default", "connection": connection, "delay": delay, "chain": list(chain or [])})
        return f"fake-{len(self.pushed)}"

    async def run_now(self, job: Job) -> Any:
        self.pushed.append({"job": job, "queue": "sync", "connection": "sync", "delay": None, "chain": []})
        return None

    def _matching(self, job_class: type[Job], callback: Callable[[Job], bool] | None, queue: str | None = None) -> list[dict[str, Any]]:
        return [p for p in self.pushed if isinstance(p["job"], job_class) and (callback is None or callback(p["job"]))
                and (queue is None or p["queue"] == queue)]

    def assert_pushed(self, job_class: type[Job], callback: Callable[[Job], bool] | None = None, times: int | None = None) -> None:
        found = self._matching(job_class, callback)
        assert found, f"The expected [{job_class.__name__}] job was not pushed."
        if times is not None:
            assert len(found) == times, f"[{job_class.__name__}] was pushed {len(found)} times, expected {times}."

    def assert_pushed_on(self, queue: str, job_class: type[Job], callback: Callable[[Job], bool] | None = None) -> None:
        assert self._matching(job_class, callback, queue), f"The expected [{job_class.__name__}] job was not pushed on [{queue}]."

    def assert_not_pushed(self, job_class: type[Job], callback: Callable[[Job], bool] | None = None) -> None:
        assert not self._matching(job_class, callback), f"[{job_class.__name__}] was unexpectedly pushed."

    def assert_nothing_pushed(self) -> None:
        assert not self.pushed, f"{len(self.pushed)} jobs were pushed unexpectedly."

    def assert_chained(self, job_class: type[Job], chain: list[type[Job]]) -> None:
        for p in self._matching(job_class, None):
            if [type(j) for j in p["chain"]] == chain:
                return
        raise AssertionError(f"[{job_class.__name__}] was not pushed with the expected chain.")
