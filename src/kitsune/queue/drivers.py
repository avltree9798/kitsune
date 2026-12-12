"""Queue drivers. A driver moves opaque JSON strings; it knows nothing about jobs."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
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
    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:
        raise NotImplementedError

    async def pop(self, queue: str) -> Reserved | None:
        raise NotImplementedError

    async def delete(self, queue: str, reserved: Reserved) -> None:
        raise NotImplementedError

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:
        raise NotImplementedError

    async def size(self, queue: str) -> int:
        raise NotImplementedError

    async def clear(self, queue: str) -> int:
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


class SqsDriver(Driver):
    """Amazon SQS over its JSON API (so no SDK): standard and FIFO queues, long delays refused rather than silently truncated."""

    MAX_DELAY = 900

    def __init__(self, config: dict[str, Any], retry_after: int = 90) -> None:
        from kitsune.support.aws import AwsClient

        self.aws = AwsClient(config, "sqs")
        self.prefix = (config.get("prefix") or "").rstrip("/")
        self.suffix = config.get("suffix", "")
        self.wait = int(config.get("wait_time", 0))
        self.retry_after = retry_after
        self._urls: dict[str, str] = {}

    async def _call(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        url = self.aws.host_url(f"sqs.{self.aws.region}.amazonaws.com") + "/"
        response = await self.aws.request("POST", url, headers={"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": f"AmazonSQS.{action}"},
                                          body=json.dumps(body).encode())
        return response.json() if response.content else {}

    async def _url(self, queue: str) -> str:
        if queue.startswith(("http://", "https://")):
            return queue
        name = queue + self.suffix
        if name not in self._urls:
            if self.prefix:
                self._urls[name] = f"{self.prefix}/{name}"
            else:
                self._urls[name] = (await self._call("GetQueueUrl", {"QueueName": name}))["QueueUrl"]
        return self._urls[name]

    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:
        if delay > self.MAX_DELAY:
            raise ValueError(f"SQS cannot delay a message by more than {self.MAX_DELAY} seconds (asked for {delay}).")
        body: dict[str, Any] = {"QueueUrl": await self._url(queue), "MessageBody": json.dumps(payload)}
        if queue.endswith(".fifo"):
            body["MessageGroupId"] = str(payload.get("group") or "default")
            body["MessageDeduplicationId"] = payload["id"]
        elif delay > 0:
            body["DelaySeconds"] = delay
        await self._call("SendMessage", body)
        return payload["id"]

    async def pop(self, queue: str) -> Reserved | None:
        result = await self._call("ReceiveMessage", {"QueueUrl": await self._url(queue), "MaxNumberOfMessages": 1, "WaitTimeSeconds": self.wait,
                                                     "VisibilityTimeout": self.retry_after, "AttributeNames": ["ApproximateReceiveCount"]})
        messages = result.get("Messages") or []
        if not messages:
            return None
        message = messages[0]
        payload = json.loads(message["Body"])
        payload["attempts"] = int(message.get("Attributes", {}).get("ApproximateReceiveCount", 1))
        return Reserved(payload, message["ReceiptHandle"], payload["id"], payload["attempts"])

    async def delete(self, queue: str, reserved: Reserved) -> None:
        await self._call("DeleteMessage", {"QueueUrl": await self._url(queue), "ReceiptHandle": reserved.raw})

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:
        await self._call("ChangeMessageVisibility", {"QueueUrl": await self._url(queue), "ReceiptHandle": reserved.raw, "VisibilityTimeout": min(max(delay, 0), 43200 - self.retry_after)})   # SQS counts the 12-hour cap from first receipt

    async def size(self, queue: str) -> int:
        attributes = (await self._call("GetQueueAttributes", {"QueueUrl": await self._url(queue), "AttributeNames": [
            "ApproximateNumberOfMessages", "ApproximateNumberOfMessagesDelayed", "ApproximateNumberOfMessagesNotVisible"]}))["Attributes"]
        return sum(int(v) for v in attributes.values())

    async def clear(self, queue: str) -> int:
        from kitsune.support.aws import AwsError

        count = await self.size(queue)
        try:
            await self._call("PurgeQueue", {"QueueUrl": await self._url(queue)})
        except AwsError as exc:
            if exc.code != "PurgeQueueInProgress":              # SQS allows one purge per queue per minute: drain what is visible instead
                raise
            while (reserved := await self.pop(queue)) is not None:
                await self.delete(queue, reserved)
        return count


class BeanstalkdDriver(Driver):
    """Beanstalkd over its text protocol (one connection, guarded by a lock). ``retry_after`` is the time-to-run before a reserved job returns."""

    def __init__(self, host: str = "127.0.0.1", port: int = 11300, retry_after: int = 90, timeout: float = 10) -> None:
        self.host, self.port, self.retry_after, self.timeout = host, port, retry_after, timeout
        self._reader: Any = None
        self._writer: Any = None
        self._lock = None
        self._using = "default"
        self._watching = {"default"}

    # -- protocol -------------------------------------------------------------------------------------------------------------
    async def _connect(self) -> None:
        import asyncio

        if self._writer is None or self._writer.is_closing():
            self._reader, self._writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
            self._using, self._watching = "default", {"default"}

    async def _command(self, line: str, body: bytes | None = None, expect_body: bool = False) -> tuple[list[str], bytes]:
        import asyncio

        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            await self._connect()
            try:
                self._writer.write(line.encode() + b"\r\n" + (body + b"\r\n" if body is not None else b""))
                await self._writer.drain()
                status = (await asyncio.wait_for(self._reader.readline(), self.timeout)).decode().rstrip("\r\n").split(" ")
                data = b""
                if expect_body and status[0] in ("RESERVED", "FOUND", "OK"):
                    data = (await asyncio.wait_for(self._reader.readexactly(int(status[-1]) + 2), self.timeout))[:-2]
            except Exception:
                self._writer.close()
                raise
            return status, data

    async def _use(self, tube: str) -> None:
        if self._using != tube:
            await self._command(f"use {tube}")
            self._using = tube

    async def _watch_only(self, tube: str) -> None:
        if self._watching != {tube}:
            await self._command(f"watch {tube}")
            for other in self._watching - {tube}:
                await self._command(f"ignore {other}")
            self._watching = {tube}

    # -- driver ---------------------------------------------------------------------------------------------------------------
    async def push(self, queue: str, payload: dict[str, Any], delay: int = 0) -> str:
        data = json.dumps(payload).encode()
        await self._use(queue)
        status, _ = await self._command(f"put 1024 {max(0, delay)} {self.retry_after} {len(data)}", data)
        if status[0] != "INSERTED":
            raise RuntimeError(f"Beanstalkd refused the job: {' '.join(status)}")
        return payload["id"]

    async def pop(self, queue: str) -> Reserved | None:
        await self._watch_only(queue)
        status, data = await self._command("reserve-with-timeout 0", expect_body=True)
        if status[0] != "RESERVED":
            return None
        job_id = status[1]
        stats, text = await self._command(f"stats-job {job_id}", expect_body=True)
        reserves = int(next((line.split(": ")[1] for line in text.decode().splitlines() if line.startswith("reserves:")), "1"))
        payload = json.loads(data)
        payload["attempts"] = reserves
        return Reserved(payload, job_id, payload["id"], reserves)

    async def delete(self, queue: str, reserved: Reserved) -> None:
        await self._command(f"delete {reserved.raw}")

    async def release(self, queue: str, reserved: Reserved, delay: int = 0) -> None:
        await self._command(f"release {reserved.raw} 1024 {max(0, delay)}")

    async def _stats(self, queue: str) -> dict[str, int]:
        status, text = await self._command(f"stats-tube {queue}", expect_body=True)
        if status[0] != "OK":
            return {}
        return {k: int(v) for k, v in (line.split(": ", 1) for line in text.decode().splitlines() if ": " in line and line.split(": ", 1)[1].lstrip("-").isdigit())}

    async def size(self, queue: str) -> int:
        stats = await self._stats(queue)
        return sum(stats.get(k, 0) for k in ("current-jobs-ready", "current-jobs-delayed", "current-jobs-reserved", "current-jobs-buried"))

    async def clear(self, queue: str) -> int:
        removed = 0
        await self._watch_only(queue)
        for peek in ("peek-ready", "peek-delayed", "peek-buried"):
            while True:
                status, _ = await self._command(peek, expect_body=True)
                if status[0] != "FOUND":
                    break
                await self._command(f"delete {status[1]}")
                removed += 1
        return removed

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
