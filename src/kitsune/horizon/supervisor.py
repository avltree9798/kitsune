"""Supervisors keep a pool of queue workers per queue and rebalance them by load; the master runs supervisors and publishes heartbeats."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from typing import Any, Protocol


class WorkerHandle(Protocol):
    def alive(self) -> bool: ...

    async def terminate(self) -> None: ...


class SubprocessSpawner:
    """Real workers: ``python shokunin queue:work`` child processes, so a crashing or leaking job can never take the supervisor down."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def spawn(self, connection: str, queues: list[str], options: dict[str, Any]) -> "SubprocessHandle":
        args = [sys.executable, os.path.join(self.app.base_path(), "shokunin"), "queue:work", connection, f"--queue={','.join(queues)}", f"--sleep={options.get('sleep', 3)}",
                f"--tries={options.get('tries', 1)}"]
        if options.get("max_time"):
            args.append(f"--max-time={options['max_time']}")
        process = await asyncio.create_subprocess_exec(*args, cwd=self.app.base_path(), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return SubprocessHandle(process)


class SubprocessHandle:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process

    def alive(self) -> bool:
        return self.process.returncode is None

    async def terminate(self) -> None:
        if self.alive():
            self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), 10)
            except asyncio.TimeoutError:
                self.process.kill()
                await self.process.wait()


class InProcessSpawner:
    """Workers as asyncio tasks inside the Horizon process: handy for development and tests (no isolation between jobs)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def spawn(self, connection: str, queues: list[str], options: dict[str, Any]) -> "TaskHandle":
        from kitsune.queue.worker import Worker

        worker = Worker(self.app)
        return TaskHandle(asyncio.ensure_future(worker.run(connection, queues, float(options.get("sleep", 0.05)), tries=options.get("tries"))))


class TaskHandle:
    def __init__(self, task: "asyncio.Future[Any]") -> None:
        self.task = task

    def alive(self) -> bool:
        return not self.task.done()

    async def terminate(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


def balance(current: dict[str, int], load: dict[str, float], mode: str | bool, minimum: int, maximum: int, max_shift: int = 1) -> dict[str, int]:
    """The process count each queue should have next.

    ``false`` keeps ``maximum`` processes on one shared pool (handled by the caller); ``simple`` splits ``maximum`` evenly; ``auto`` splits it by load (never below
    ``minimum`` each, never above ``maximum`` in total) and moves each queue by at most ``max_shift`` per call so the pools do not thrash.
    """
    queues = list(current)
    if not queues:
        return {}
    if mode == "simple":
        base, extra = divmod(maximum, len(queues))
        return {q: max(minimum, base + (1 if i < extra else 0)) for i, q in enumerate(queues)}
    total_load = sum(max(0.0, load.get(q, 0.0)) for q in queues)
    spare = max(0, maximum - minimum * len(queues))
    if total_load <= 0:
        target = {q: minimum for q in queues}
    else:
        shares = {q: spare * max(0.0, load.get(q, 0.0)) / total_load for q in queues}
        target = {q: minimum + int(shares[q]) for q in queues}
        left = spare - sum(int(shares[q]) for q in queues)
        for q in sorted(queues, key=lambda q: shares[q] - int(shares[q]), reverse=True)[:left]:
            target[q] += 1
    out = {}
    for q in queues:
        step = max(-max_shift, min(max_shift, target[q] - current[q]))
        out[q] = current[q] + step
    return out


class Supervisor:
    def __init__(self, app: Any, name: str, options: dict[str, Any], spawner: Any) -> None:
        self.app, self.name, self.options, self.spawner = app, name, options, spawner
        self.connection = options.get("connection") or app.make("queue").default_connection()
        queues = options.get("queue", ["default"])
        self.queues = queues.split(",") if isinstance(queues, str) else list(queues)
        self.mode = options.get("balance", "simple")
        self.minimum = int(options.get("min_processes", 1))
        self.maximum = int(options.get("max_processes", options.get("processes", 1)))
        self.max_shift = int(options.get("balance_max_shift", 1))
        self.cooldown = float(options.get("balance_cooldown", 3))
        self.pools: dict[str, list[Any]] = {}
        self.paused = False
        self._last_balance = 0.0
        self._targets: dict[str, int] = {}

    def counts(self) -> dict[str, int]:
        return {pool: len([h for h in handles if h.alive()]) for pool, handles in self.pools.items()}

    async def _load(self) -> dict[str, float]:
        """Seconds of work waiting per queue: jobs pending times their average runtime."""
        manager = self.app.make("horizon")
        out = {}
        for queue in self.queues:
            size = await self.app.make("queue").size(queue, self.connection)
            average = await manager.average_runtime(queue)
            out[queue] = size * max(average, 0.001)
        return out

    async def _resize(self, pool: str, target: int, queues: list[str]) -> None:
        handles = [h for h in self.pools.setdefault(pool, []) if h.alive()]
        while len(handles) < target:
            handles.append(await self.spawner.spawn(self.connection, queues, self.options))
        while len(handles) > target:
            await handles.pop().terminate()
        self.pools[pool] = handles

    async def tick(self, now: float | None = None) -> dict[str, int]:
        """Reconcile once: respawn dead workers, apply a pause, rebalance (respecting the cooldown). Returns the live counts."""
        now = now if now is not None else time.monotonic()
        if self.paused:
            for pool in list(self.pools):
                await self._resize(pool, 0, [])
            return self.counts()
        if self.mode is False or self.mode == "false":
            await self._resize("*", self.maximum, self.queues)
            return self.counts()
        current = {q: len([h for h in self.pools.get(q, []) if h.alive()]) for q in self.queues}
        if not self.pools:
            current = {q: self.minimum for q in self.queues}
            for q in self.queues:
                await self._resize(q, self.minimum, [q])
            self._targets = dict(current)
            self._last_balance = now
            return self.counts()
        if self.mode == "auto" and now - self._last_balance < self.cooldown:
            for q in self.queues:                                          # between rebalances only replace workers that died
                await self._resize(q, self._targets.get(q, self.minimum), [q])
            return self.counts()
        desired = balance({q: max(current[q], 0) for q in self.queues}, await self._load() if self.mode == "auto" else {}, self.mode, self.minimum, self.maximum, self.max_shift)
        for q, target in desired.items():
            await self._resize(q, target, [q])
        self._targets = desired
        self._last_balance = now
        return self.counts()

    async def stop(self) -> None:
        for pool in list(self.pools):
            await self._resize(pool, 0, [])

    def status(self) -> dict[str, Any]:
        return {"name": self.name, "connection": self.connection, "queues": self.queues, "balance": self.mode, "processes": self.counts(), "paused": self.paused,
                "min_processes": self.minimum, "max_processes": self.maximum}


class Master:
    """Runs the environment's supervisors until told to terminate, publishing a heartbeat that the dashboard and ``horizon:status`` read."""

    HEARTBEAT_TTL = 30

    def __init__(self, app: Any, environment: str | None = None, spawner: Any = None) -> None:
        self.app = app
        self.environment = environment or app.make("config").get("app.env", "production")
        self.spawner = spawner or SubprocessSpawner(app)
        self.name = f"{os.uname().nodename}-{os.getpid()}"
        self.supervisors: list[Supervisor] = []
        self.status = "inactive"

    def configure(self) -> list[Supervisor]:
        config = self.app.make("config").get("horizon", {}) or {}
        defaults = config.get("defaults", {}) or {}
        environments = config.get("environments", {}) or {}
        supervisors = environments[self.environment] if self.environment in environments else (environments.get("*") or {})
        self.supervisors = [Supervisor(self.app, name, {**defaults.get(name, {}), **options}, self.spawner) for name, options in supervisors.items()]
        return self.supervisors

    async def heartbeat(self) -> None:
        cache = self.app.make("horizon").cache
        record = {"name": self.name, "pid": os.getpid(), "status": self.status, "environment": self.environment, "at": time.time(), "supervisors": [s.status() for s in self.supervisors]}
        await cache.put(f"horizon:master:{self.name}", json.dumps(record), self.HEARTBEAT_TTL)
        names = json.loads(await cache.get("horizon:masters", "[]") or "[]")
        if self.name not in names:
            await cache.forever("horizon:masters", json.dumps([*names, self.name]))

    async def run(self, interval: float = 1.0, max_ticks: int | None = None) -> None:
        horizon = self.app.make("horizon")
        self.configure()
        self.status = "running"
        ticks = 0
        try:
            while True:
                if await horizon.terminate_requested(self.name):
                    break
                paused = await horizon.is_paused()
                self.status = "paused" if paused else "running"
                for supervisor in self.supervisors:
                    supervisor.paused = paused
                    await supervisor.tick()
                await self.heartbeat()
                await horizon.check_waits()
                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                await asyncio.sleep(interval)
        finally:
            for supervisor in self.supervisors:
                await supervisor.stop()
            self.status = "inactive"
            await horizon.forget_master(self.name)
