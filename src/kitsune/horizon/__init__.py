"""Horizon: supervised queue workers with auto-balancing, throughput/runtime metrics, job tags, failed-job retry, wait-time alerts and a dashboard.

Register ``kitsune.horizon.HorizonServiceProvider``, configure ``horizon.environments`` (supervisors) and run ``shokunin horizon``. The dashboard lives at ``/horizon``
and is open only in the ``local`` environment until ``Horizon.auth(...)`` says otherwise.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from kitsune.horizon.metrics import Recorder, minute_of
from kitsune.horizon.supervisor import InProcessSpawner, Master, Supervisor, SubprocessSpawner, balance


class LongWaitDetected:
    """Dispatched when a queue's estimated wait exceeds its threshold (``horizon.waits``)."""

    def __init__(self, connection: str, queue: str, seconds: int) -> None:
        self.connection, self.queue, self.seconds = connection, queue, seconds


class HorizonManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._auth: Callable[..., Any] | None = None
        self._recorder: Recorder | None = None

    # -- plumbing --------------------------------------------------------------------------------------------------------------------
    def setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"horizon.{key}", default)

    @property
    def cache(self) -> Any:
        return self.app.make("cache").store(self.setting("store"))

    @property
    def recorder(self) -> Recorder:
        if self._recorder is None or self._recorder.cache is not self.cache:
            self._recorder = Recorder(self.cache, self.setting("trim"))
        return self._recorder

    def auth(self, callback: Callable[..., Any]) -> None:
        """``Horizon.auth(lambda user: user is not None and user.is_admin)``; callbacks may be async."""
        self._auth = callback

    async def authorised(self, user: Any) -> bool:
        import inspect

        if self._auth is None:
            return self.app.environment("local") is True
        result = self._auth(user)
        return bool(await result if inspect.isawaitable(result) else result)

    # -- events ----------------------------------------------------------------------------------------------------------------------
    async def on_queued(self, event: Any) -> None:
        await self.recorder.pushed(event.payload, event.connection, event.job)

    async def on_processing(self, event: Any) -> None:
        await self.recorder.started(event.payload, event.connection, event.job)

    async def on_processed(self, event: Any) -> None:
        await self.recorder.completed(event.payload, event.connection)

    async def on_failed(self, event: Any) -> None:
        await self.recorder.failed(event.payload, event.connection, event.exception)

    # -- control flags -----------------------------------------------------------------------------------------------------------------
    async def pause(self) -> None:
        await self.cache.forever("horizon:paused", "1")

    async def resume(self) -> None:
        await self.cache.forget("horizon:paused")

    async def is_paused(self) -> bool:
        return await self.cache.get("horizon:paused") is not None

    async def request_terminate(self, master: str | None = None) -> int:
        names = [master] if master else await self.master_names()
        for name in names:
            await self.cache.put(f"horizon:terminate:{name}", "1", 120)
        return len(names)

    async def terminate_requested(self, name: str) -> bool:
        flag = f"horizon:terminate:{name}"
        if await self.cache.get(flag) is None:
            return False
        await self.cache.forget(flag)
        return True

    # -- masters -----------------------------------------------------------------------------------------------------------------------
    async def master_names(self) -> list[str]:
        return json.loads(await self.cache.get("horizon:masters", "[]") or "[]")

    async def masters(self) -> list[dict[str, Any]]:
        out = []
        for name in await self.master_names():
            raw = await self.cache.get(f"horizon:master:{name}")
            if raw:
                out.append(json.loads(raw))
        return out

    async def forget_master(self, name: str) -> None:
        await self.cache.forget(f"horizon:master:{name}")
        names = [n for n in await self.master_names() if n != name]
        await self.cache.forever("horizon:masters", json.dumps(names))

    async def status(self) -> str:
        masters = await self.masters()
        if not masters:
            return "inactive"
        return "paused" if await self.is_paused() or all(m["status"] == "paused" for m in masters) else "running"

    # -- metrics -----------------------------------------------------------------------------------------------------------------------
    async def average_runtime(self, queue: str, minutes: int = 60) -> float:
        points = await self.recorder.series(f"queue:{queue}", minutes)
        total = sum(p["count"] for p in points)
        return (sum(p["avg_ms"] * p["count"] for p in points) / total / 1000.0) if total else 0.0

    async def processes(self, queue: str) -> int:
        count = 0
        for master in await self.masters():
            for supervisor in master["supervisors"]:
                if queue in supervisor["queues"]:
                    counts = supervisor["processes"]
                    count += counts.get(queue, 0) + counts.get("*", 0)
        return count

    async def workload(self) -> list[dict[str, Any]]:
        queues: dict[tuple[str, str], None] = {}
        for master in await self.masters():
            for supervisor in master["supervisors"]:
                for queue in supervisor["queues"]:
                    queues[(supervisor["connection"], queue)] = None
        out = []
        for connection, queue in queues:
            length = await self.app.make("queue").size(queue, connection)
            processes = await self.processes(queue)
            runtime = await self.average_runtime(queue)
            wait = int(length * runtime / max(processes, 1)) if length else 0
            out.append({"connection": connection, "queue": queue, "length": length, "processes": processes, "wait": wait})
        return out

    async def stats(self) -> dict[str, Any]:
        recorder = self.recorder
        hour = await recorder.series("all", 60)
        failed = await self.app.make("queue").failed.count()
        workload = await self.workload()
        recent = hour[-1]["count"] if hour else 0
        busiest = max(workload, key=lambda w: w["wait"], default=None)
        return {"status": await self.status(), "jobs_per_minute": recent, "jobs_past_hour": sum(p["count"] for p in hour), "failed_jobs": failed,
                "processes": sum(w["processes"] for w in workload), "max_wait_queue": busiest["queue"] if busiest else None, "max_wait_seconds": busiest["wait"] if busiest else 0,
                "queues": len(workload), "paused": await self.is_paused()}

    async def recent_jobs(self, status: str | None = None, tag: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        ids = await self.recorder.ids(f"tag:{tag}" if tag else "recent")
        out = []
        for job_id in ids:
            record = await self.recorder.get_job(job_id)
            if record and (status is None or record["status"] == status):
                out.append(record)
            if len(out) >= limit:
                break
        return out

    async def failed_jobs(self) -> list[dict[str, Any]]:
        out = []
        for row in await self.app.make("queue").failed.all():
            payload = row.get("payload")
            payload = json.loads(payload) if isinstance(payload, str) else (payload or {})
            out.append({"id": row["uuid"], "connection": row.get("connection"), "queue": row.get("queue"), "name": str(payload.get("job", "")).rsplit(":", 1)[-1],
                        "exception": (str(row.get("exception", "")).strip().splitlines() or [""])[-1][:500], "failed_at": str(row.get("failed_at", ""))})
        return out

    async def retry(self, uid: str) -> bool:

        failed = self.app.make("queue").failed
        row = await failed.find(uid)
        if row is None:
            return False
        payload = row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])
        payload["attempts"] = 0
        await self.app.make("queue").push_payload(payload, row["connection"], row["queue"])
        await failed.forget(uid)
        return True

    async def metrics(self, kind: str, minutes: int = 60) -> dict[str, list[dict[str, Any]]]:
        names = await self.recorder.names("job" if kind == "jobs" else "queue")
        return {name: await self.recorder.series(f"{'job' if kind == 'jobs' else 'queue'}:{name}", minutes) for name in names}

    async def monitored_tags(self) -> list[str]:
        raw = await self.cache.get("horizon:monitoring", "[]")
        return json.loads(raw or "[]")

    async def monitor(self, tag: str) -> None:
        tags = await self.monitored_tags()
        if tag not in tags:
            await self.cache.forever("horizon:monitoring", json.dumps([*tags, tag]))

    async def stop_monitoring(self, tag: str) -> None:
        await self.cache.forever("horizon:monitoring", json.dumps([t for t in await self.monitored_tags() if t != tag]))

    async def check_waits(self, now: float | None = None) -> list[LongWaitDetected]:
        """Dispatch :class:`LongWaitDetected` for each queue over its ``horizon.waits`` threshold (at most once a minute per queue)."""
        raised = []
        thresholds = self.setting("waits", {}) or {}
        if not thresholds:
            return raised
        for entry in await self.workload():
            limit = thresholds.get(f"{entry['connection']}:{entry['queue']}")
            if limit is None or entry["wait"] <= int(limit):
                continue
            if not await self.cache.add(f"horizon:wait-alert:{entry['connection']}:{entry['queue']}", "1", 60):
                continue
            event = LongWaitDetected(entry["connection"], entry["queue"], entry["wait"])
            await self.app.make("events").dispatch(event)
            raised.append(event)
        return raised

    async def clear(self, queue: str | None = None, connection: str | None = None) -> int:
        return await self.app.make("queue").clear(queue, connection)

    async def snapshot(self) -> dict[str, Any]:
        """A point-in-time summary stored for the dashboard's history (also what ``horizon:snapshot`` prints)."""
        data = {"at": time.time(), "minute": minute_of(), "workload": await self.workload(), "stats": await self.stats()}
        await self.cache.put("horizon:snapshot", json.dumps(data, default=str), 3600)
        return data


from kitsune.horizon.dashboard import DashboardController  # noqa: E402
from kitsune.horizon.provider import HorizonServiceProvider  # noqa: E402

__all__ = ["DashboardController", "HorizonManager", "HorizonServiceProvider", "InProcessSpawner", "LongWaitDetected", "Master", "Recorder", "SubprocessSpawner", "Supervisor", "balance"]
