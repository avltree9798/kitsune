"""Queue drivers. A driver moves opaque JSON strings; it knows nothing about jobs."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Reserved:
    """A job taken off the queue by a worker (``raw`` is what the driver needs to acknowledge it)."""

    payload: dict[str, Any]
    raw: Any
    id: str
    attempts: int = 0


def _delay_seconds(delay: Any) -> int:
    if delay is None:
        return 0
    if hasattr(delay, "total_seconds"):
        return max(0, int(delay.total_seconds()))
    if hasattr(delay, "timestamp"):
        return max(0, int(delay.timestamp() - time.time()))
    return max(0, int(delay))


class Driver:
    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    async def pop(self, queue: str) -> Reserved | None:  # pragma: no cover
        raise NotImplementedError

    async def delete(self, queue: str, reserved: Reserved) -> None:  # pragma: no cover
        raise NotImplementedError

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:  # pragma: no cover
        raise NotImplementedError

    async def size(self, queue: str) -> int:  # pragma: no cover
        raise NotImplementedError

    async def clear(self, queue: str) -> int:  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------------------------------------------------------------
class MemoryDriver(Driver):
    """In-process queue: for tests and single-process development (a separate ``queue:work`` cannot see it)."""

    def __init__(self, retry_after: int = 90) -> None:
        self.retry_after = retry_after
        self.jobs: dict[str, list[dict[str, Any]]] = {}      # queue -> [{id, payload, available_at, reserved_at}]

    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:
        jid = payload.get("id") or uuid.uuid4().hex
        self.jobs.setdefault(queue, []).append({"id": jid, "payload": payload, "available_at": time.time() + delay, "reserved_at": None})
        return jid

    async def pop(self, queue: str) -> Reserved | None:
        now = time.time()
        for entry in self.jobs.get(queue, []):
            stale = entry["reserved_at"] is not None and entry["reserved_at"] + self.retry_after <= now
            if entry["available_at"] <= now and (entry["reserved_at"] is None or stale):
                entry["reserved_at"] = now
                entry["payload"]["attempts"] = entry["payload"].get("attempts", 0) + 1
                return Reserved(entry["payload"], entry, entry["id"], entry["payload"]["attempts"])
        return None

    async def delete(self, queue: str, reserved: Reserved) -> None:
        self.jobs[queue] = [e for e in self.jobs.get(queue, []) if e is not reserved.raw]

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:
        reserved.raw["reserved_at"] = None
        reserved.raw["available_at"] = time.time() + delay

    async def size(self, queue: str) -> int:
        return len(self.jobs.get(queue, []))

    async def clear(self, queue: str) -> int:
        n = len(self.jobs.get(queue, []))
        self.jobs[queue] = []
        return n


# ---------------------------------------------------------------------------------------------------------------------
class DatabaseDriver(Driver):
    """``jobs`` table (``shokunin queue:table``). A job is claimed with one conditional ``UPDATE``: two workers can never get it."""

    def __init__(self, db: Any, table: str = "jobs", connection: str | None = None, retry_after: int = 90) -> None:
        self.db, self.table, self.connection, self.retry_after = db, table, connection, retry_after

    def _q(self) -> Any:
        return self.db.table(self.table, self.connection)

    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:
        now = int(time.time())
        await self._q().insert({"queue": queue, "payload": json.dumps(payload), "attempts": payload.get("attempts", 0),
                                "reserved_at": None, "available_at": now + delay, "created_at": now})
        return payload["id"]

    async def pop(self, queue: str) -> Reserved | None:
        now = int(time.time())
        for _ in range(5):                                           # a few candidates, in case another worker wins the race
            row = await (self._q().where("queue", queue).where("available_at", "<=", now)
                         .where(lambda q: q.where_null("reserved_at").or_where("reserved_at", "<=", now - self.retry_after))
                         .order_by("id").first())
            if row is None:
                return None
            claimed = await (self._q().where("id", row["id"])
                             .where(lambda q: q.where_null("reserved_at").or_where("reserved_at", "<=", now - self.retry_after))
                             .update({"reserved_at": now, "attempts": row["attempts"] + 1}))
            if claimed:
                payload = json.loads(row["payload"])
                payload["attempts"] = row["attempts"] + 1
                return Reserved(payload, row["id"], payload["id"], payload["attempts"])
        return None

    async def delete(self, queue: str, reserved: Reserved) -> None:
        await self._q().where("id", reserved.raw).delete()

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:
        await self._q().where("id", reserved.raw).update({"reserved_at": None, "available_at": int(time.time()) + delay})

    async def size(self, queue: str) -> int:
        return await self._q().where("queue", queue).count()

    async def clear(self, queue: str) -> int:
        return await self._q().where("queue", queue).delete()


# ---------------------------------------------------------------------------------------------------------------------
class RedisDriver(Driver):
    """Redis lists/sorted sets: ``queues:<q>`` (ready), ``:delayed`` and ``:reserved`` (scored by time). Reservation is one Lua script."""

    _RESERVE = """
    local due = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
    for _, j in ipairs(due) do redis.call('ZREM', KEYS[2], j); redis.call('RPUSH', KEYS[1], j) end
    local stale = redis.call('ZRANGEBYSCORE', KEYS[3], '-inf', ARGV[1])
    for _, j in ipairs(stale) do redis.call('ZREM', KEYS[3], j); redis.call('RPUSH', KEYS[1], j) end
    local job = redis.call('LPOP', KEYS[1])
    if job then redis.call('ZADD', KEYS[3], ARGV[2], job) end
    return job
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 6379, db: int = 0, password: str | None = None, prefix: str = "queues:",
                 retry_after: int = 90) -> None:
        import redis.asyncio as aioredis

        self.client = aioredis.Redis(host=host, port=port, db=db, password=password, decode_responses=True)
        self.prefix, self.retry_after = prefix, retry_after

    def _keys(self, queue: str) -> list[str]:
        base = f"{self.prefix}{queue}"
        return [base, f"{base}:delayed", f"{base}:reserved"]

    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:
        ready, delayed, _ = self._keys(queue)
        raw = json.dumps(payload)
        if delay > 0:
            await self.client.zadd(delayed, {raw: time.time() + delay})
        else:
            await self.client.rpush(ready, raw)
        return payload["id"]

    async def pop(self, queue: str) -> Reserved | None:
        now = time.time()
        raw = await self.client.eval(self._RESERVE, 3, *self._keys(queue), now, now + self.retry_after)
        if raw is None:
            return None
        payload = json.loads(raw)
        payload["attempts"] = payload.get("attempts", 0) + 1
        return Reserved(payload, raw, payload["id"], payload["attempts"])

    async def delete(self, queue: str, reserved: Reserved) -> None:
        await self.client.zrem(self._keys(queue)[2], reserved.raw)

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:
        _, delayed, reserved_key = self._keys(queue)
        await self.client.zrem(reserved_key, reserved.raw)
        await self.client.zadd(delayed, {json.dumps(reserved.payload): time.time() + delay})

    async def size(self, queue: str) -> int:
        ready, delayed, reserved = self._keys(queue)
        return await self.client.llen(ready) + await self.client.zcard(delayed) + await self.client.zcard(reserved)

    async def clear(self, queue: str) -> int:
        n = await self.size(queue)
        await self.client.delete(*self._keys(queue))
        return n

    async def close(self) -> None:
        await self.client.aclose()
