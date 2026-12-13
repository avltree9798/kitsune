"""Horizon's recorder: job lifecycle events become cached job records, per-minute throughput and runtime counters, and a capped recent-jobs index."""

from __future__ import annotations

import json
import time
from typing import Any

MINUTE = 60


def minute_of(now: float | None = None) -> int:
    return int((now if now is not None else time.time()) // MINUTE)


def job_name(payload: dict[str, Any]) -> str:
    path = str(payload.get("job", ""))
    return path.rsplit(":", 1)[-1] or "unknown"


def job_tags(payload: dict[str, Any], job: Any = None) -> list[str]:
    """Tags a job declares through ``tags()``; models carried by the job are tagged ``ClassName:id`` automatically."""
    tags: list[str] = []
    if job is not None and hasattr(job, "tags"):
        try:
            tags.extend(str(t) for t in job.tags())
        except Exception:                                  # a broken tags() must never break job processing
            pass
    if job is not None:
        for value in vars(job).values():
            if hasattr(value, "get_key") and hasattr(value, "__table__"):
                tags.append(f"{type(value).__name__}:{value.get_key()}")
    return list(dict.fromkeys(tags))


class Recorder:
    """Writes to a cache repository. Every key carries a TTL, so Horizon can never fill the cache store."""

    def __init__(self, repository: Any, trim: dict[str, int] | None = None) -> None:
        self.cache = repository
        trim = trim or {}
        self.recent_ttl = int(trim.get("recent", 60)) * 60
        self.failed_ttl = int(trim.get("failed", 10080)) * 60
        self.metrics_ttl = int(trim.get("metrics", 1440)) * 60
        self.index_limit = int(trim.get("index", 1000))

    # -- job records ----------------------------------------------------------------------------------------------------------------
    def _key(self, job_id: str) -> str:
        return f"horizon:job:{job_id}"

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        raw = await self.cache.get(self._key(job_id))
        return json.loads(raw) if raw else None

    async def _save(self, record: dict[str, Any], ttl: int) -> None:
        await self.cache.put(self._key(record["id"]), json.dumps(record, default=str), ttl)

    async def _index(self, name: str, job_id: str) -> None:
        lock = self.cache.lock(f"horizon:index-lock:{name}", 5)
        if not await lock.acquire():
            return                                         # best effort: losing one index entry beats blocking a worker
        try:
            ids = json.loads(await self.cache.get(f"horizon:index:{name}") or "[]")
            if job_id in ids:
                ids.remove(job_id)
            ids.insert(0, job_id)
            await self.cache.put(f"horizon:index:{name}", json.dumps(ids[: self.index_limit]), max(self.recent_ttl, self.failed_ttl))
        finally:
            await lock.release()

    async def ids(self, name: str) -> list[str]:
        return json.loads(await self.cache.get(f"horizon:index:{name}") or "[]")

    async def pushed(self, payload: dict[str, Any], connection: str, job: Any = None) -> None:
        record = {"id": payload["id"], "name": job_name(payload), "class": payload.get("job"), "queue": payload.get("queue", "default"), "connection": connection,
                  "status": "pending", "attempts": payload.get("attempts", 0), "tags": job_tags(payload, job), "pushed_at": time.time(), "started_at": None,
                  "completed_at": None, "runtime_ms": None, "exception": None}
        await self._save(record, self.recent_ttl)
        await self._index("recent", record["id"])
        for tag in record["tags"]:
            await self._index(f"tag:{tag}", record["id"])

    async def started(self, payload: dict[str, Any], connection: str, job: Any = None) -> None:
        record = await self.get_job(payload["id"]) or {"id": payload["id"], "name": job_name(payload), "class": payload.get("job"), "queue": payload.get("queue", "default"),
                                                       "connection": connection, "tags": job_tags(payload, job), "pushed_at": None, "exception": None}
        record.update(status="reserved", attempts=payload.get("attempts", 0), started_at=time.time())
        await self._save(record, self.recent_ttl)
        await self._index("recent", record["id"])

    async def completed(self, payload: dict[str, Any], connection: str) -> None:
        record = await self.get_job(payload["id"])
        if record is None:
            return
        now = time.time()
        runtime = int((now - (record.get("started_at") or now)) * 1000)
        record.update(status="completed", completed_at=now, runtime_ms=runtime)
        await self._save(record, self.recent_ttl)
        await self._count(record["queue"], record["name"], runtime, failed=False)
        await self._index("completed", record["id"])

    async def failed(self, payload: dict[str, Any], connection: str, exception: BaseException | None) -> None:
        record = await self.get_job(payload["id"]) or {"id": payload["id"], "name": job_name(payload), "class": payload.get("job"), "queue": payload.get("queue", "default"),
                                                       "connection": connection, "tags": [], "pushed_at": None, "started_at": None}
        now = time.time()
        runtime = int((now - (record.get("started_at") or now)) * 1000)
        record.update(status="failed", completed_at=now, runtime_ms=runtime, exception=f"{type(exception).__name__}: {exception}" if exception else None)
        await self._save(record, self.failed_ttl)
        await self._count(record["queue"], record["name"], runtime, failed=True)
        await self._index("failed", record["id"])

    # -- counters --------------------------------------------------------------------------------------------------------------------
    async def _count(self, queue: str, name: str, runtime_ms: int, failed: bool) -> None:
        minute = minute_of()
        for scope in (f"queue:{queue}", f"job:{name}", "all"):
            base = f"horizon:m:{scope}:{minute}"
            await self.cache.increment(f"{base}:count", 1, self.metrics_ttl)
            await self.cache.increment(f"{base}:ms", runtime_ms, self.metrics_ttl)
            if failed:
                await self.cache.increment(f"{base}:failed", 1, self.metrics_ttl)

    async def series(self, scope: str, minutes: int) -> list[dict[str, Any]]:
        """Oldest-first points ``{minute, count, failed, avg_ms}`` for ``queue:<name>``, ``job:<name>`` or ``all``."""
        now = minute_of()
        points = []
        for m in range(now - minutes + 1, now + 1):
            base = f"horizon:m:{scope}:{m}"
            count = int(await self.cache.get(f"{base}:count", 0) or 0)
            total = int(await self.cache.get(f"{base}:ms", 0) or 0)
            points.append({"minute": m * MINUTE, "count": count, "failed": int(await self.cache.get(f"{base}:failed", 0) or 0), "avg_ms": int(total / count) if count else 0})
        return points

    async def names(self, kind: str) -> list[str]:
        """Names seen recently (job classes or queues), from the recent index."""
        seen: dict[str, None] = {}
        for job_id in await self.ids("recent"):
            record = await self.get_job(job_id)
            if record:
                seen[record["name"] if kind == "job" else record["queue"]] = None
        return list(seen)
