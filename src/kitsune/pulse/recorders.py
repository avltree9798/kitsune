"""Pulse recorders. Each listens to one observation point of the framework and records entries; ``pulse.recorders.<name>`` in the config enables it and holds its options
(``False`` disables, ``True`` uses the defaults, a dict overrides them)."""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import socket
import subprocess
import traceback
from typing import Any, Callable

IGNORED_TABLES = ["^pulse_", "^telescope_", "^migrations$"]


def matches(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text) for p in patterns)


def grouped(groups: dict[str, str], text: str) -> str:
    """Collapse similar keys: ``{"^/users/\\d+": "/users/*"}`` turns ``/users/17/posts`` into ``/users/*``."""
    for pattern, replacement in groups.items():
        text, count = re.subn(pattern, replacement, text)
        if count:
            return text
    return text


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "server"


def source_frame(app: Any, frames: list[Any]) -> tuple[str, int] | None:
    """The innermost frame of the application's own code: not the framework, not a dependency, not the standard library."""
    import sysconfig

    import kitsune

    package, stdlib = os.path.dirname(kitsune.__file__), sysconfig.get_paths()["stdlib"]
    for frame in reversed(frames):
        name = frame.filename
        if name.startswith((package, stdlib)) or "/site-packages/" in name or name.startswith("<"):
            continue
        base = str(app.base_path)
        return (os.path.relpath(name, base) if name.startswith(base) else name), frame.lineno
    return None


class Recorder:
    name = ""

    def __init__(self, pulse: Any, options: dict[str, Any] | None = None) -> None:
        self.pulse, self.options = pulse, options or {}
        self._registered: list[tuple[Any, Callable[..., Any]]] = []
        self._unlisten: list[Callable[[], None]] = []
        self.random: Callable[[], float] = random.random

    @property
    def app(self) -> Any:
        return self.pulse.app

    def register(self) -> None:
        """Start listening. Request recorders have nothing to listen to: the middleware hands them each finished request."""

    def _tap(self, taps: Any, callback: Callable[..., Any]) -> None:
        taps.add(callback)
        self._registered.append((taps, callback))

    def _listen(self, event_class: type, callback: Callable[..., Any]) -> None:
        events = self.app.make("events")
        events.listen(event_class, callback)
        self._unlisten.append(lambda: events.forget_listener(event_class, callback))

    def unregister(self) -> None:
        for taps, callback in self._registered:
            taps.remove(callback)
        for undo in self._unlisten:
            undo()
        self._registered.clear()
        self._unlisten.clear()

    def sampled(self) -> bool:
        rate = float(self.options.get("sample_rate", 1))
        return rate >= 1 or self.random() < rate

    @property
    def scale(self) -> float:
        return float(self.options.get("sample_rate", 1))

    def threshold(self, subject: str, default: int = 1000) -> int:
        """A duration in ms: ``threshold`` is a number, or a dict of patterns to numbers (first match wins, ``default`` is the fallback)."""
        setting = self.options.get("threshold", default)
        if isinstance(setting, dict):
            for pattern, value in setting.items():
                if pattern != "default" and re.search(pattern, subject):
                    return int(value)
            return int(setting.get("default", default))
        return int(setting)


class SlowRequests(Recorder):
    name = "slow_requests"

    def on_request(self, request: Any, response: Any, milliseconds: float) -> None:
        path = "/" + request.path().lstrip("/")
        if matches(self.options.get("ignore", []), path) or milliseconds < self.threshold(path) or not self.sampled():
            return
        route = request.route()
        action = getattr(getattr(route, "action", None), "__qualname__", None) or (getattr(route, "name", None) or "") if route is not None else ""
        key = json.dumps([request.method, path, action])
        self.pulse.record("slow_request", key, round(milliseconds)).max().count().sampled(self.scale)


class UserRequests(Recorder):
    name = "user_requests"

    async def on_request(self, request: Any, response: Any, milliseconds: float) -> None:
        user = await request.user()
        if user is None or not self.sampled():
            return
        user_id = str(user.get_key())
        self.pulse.record("user_request", user_id).count().only_buckets().sampled(self.scale)
        path = "/" + request.path().lstrip("/")
        if milliseconds >= self.threshold(path) and not matches(self.options.get("ignore", []), path):
            self.pulse.record("slow_user_request", user_id).count().only_buckets().sampled(self.scale)


class UserJobs(Recorder):
    name = "user_jobs"

    def register(self) -> None:
        from kitsune.queue.events import JobQueued

        self._listen(JobQueued, self.on_queued)

    async def on_queued(self, event: Any) -> None:
        from kitsune.http.context import current_request

        request = current_request()                                       # only jobs dispatched while serving a request have a user to credit
        user = await request.user() if request is not None else None
        if user is not None and self.sampled():
            self.pulse.record("user_job", str(user.get_key())).count().only_buckets().sampled(self.scale)


class SlowQueries(Recorder):
    name = "slow_queries"
    def register(self) -> None:
        from kitsune.database.manager import DatabaseManager

        self._tap(DatabaseManager.taps, self.on_query)

    def on_query(self, sql: str, bindings: list[Any], milliseconds: float, connection: str) -> None:
        if milliseconds < self.threshold(sql) or matches(self.options.get("ignore", IGNORED_TABLES), self._table(sql)) or not self.sampled():
            return
        collapsed = re.sub(r"\(\s*(?:\?|%s|\$\d+)(?:\s*,\s*(?:\?|%s|\$\d+))*\s*\)", "(...)", sql)
        key = json.dumps([collapsed, self.location() if self.options.get("location", True) else None])
        self.pulse.record("slow_query", key, round(milliseconds)).max().count().sampled(self.scale)

    @staticmethod
    def _table(sql: str) -> str:
        match = re.search(r"\b(?:from|into|update|join|table)\s+[`\"]?([\w.]+)", sql, re.I)
        return match.group(1) if match else ""

    def location(self) -> str | None:
        """The innermost frame of the application's own code that led to the query."""
        found = source_frame(self.app, traceback.extract_stack())
        return f"{found[0]}:{found[1]}" if found else None


class SlowJobs(Recorder):
    name = "slow_jobs"

    def register(self) -> None:
        from kitsune.queue.events import JobFailed, JobProcessed, JobProcessing

        self._started: dict[str, float] = {}
        self._listen(JobProcessing, self.on_processing)
        self._listen(JobProcessed, self.on_finished)
        self._listen(JobFailed, self.on_finished)

    def on_processing(self, event: Any) -> None:
        import time

        self._started[str(event.payload.get("id"))] = time.perf_counter()

    def on_finished(self, event: Any) -> None:
        import time

        started = self._started.pop(str(event.payload.get("id")), None)
        if started is None:
            return
        milliseconds = (time.perf_counter() - started) * 1000
        name = str(event.payload.get("job", "")).rsplit(":", 1)[-1] or "unknown"
        if milliseconds < self.threshold(name) or matches(self.options.get("ignore", []), name) or not self.sampled():
            return
        self.pulse.record("slow_job", name, round(milliseconds)).max().count().sampled(self.scale)


class SlowOutgoingRequests(Recorder):
    name = "slow_outgoing_requests"

    def register(self) -> None:
        from kitsune.client import HttpClient

        self._tap(HttpClient.taps, self.on_call)

    def on_call(self, method: str, url: str, response: Any, error: Any, milliseconds: float) -> None:
        if milliseconds < self.threshold(url) or matches(self.options.get("ignore", []), url) or not self.sampled():
            return
        key = json.dumps([method.upper(), grouped(self.options.get("groups", {}), url)])
        self.pulse.record("slow_outgoing_request", key, round(milliseconds)).max().count().sampled(self.scale)


class Exceptions(Recorder):
    name = "exceptions"

    def register(self) -> None:
        handler = self.app.make("exception.handler")
        handler.report(self.on_exception)
        self._unlisten.append(lambda: handler.forget_reporter(self.on_exception))

    def on_exception(self, exc: BaseException) -> None:
        if matches(self.options.get("ignore", []), f"{type(exc).__module__}.{type(exc).__name__}") or not self.sampled():
            return
        found = source_frame(self.app, traceback.extract_tb(exc.__traceback__)) if self.options.get("location", True) else None
        where = f"{found[0]}:{found[1]}" if found else None
        import time

        self.pulse.record("exception", json.dumps([f"{type(exc).__module__}.{type(exc).__name__}", where]), int(time.time())).max().count().sampled(self.scale)


class CacheInteractions(Recorder):
    name = "cache_interactions"

    def register(self) -> None:
        from kitsune.cache.repository import Repository

        self._tap(Repository.taps, self.on_cache)

    async def on_cache(self, action: str, key: str, value: Any) -> None:
        if action not in ("hit", "missed") or matches(self.options.get("ignore", ["^pulse:", "^telescope:", "^horizon:", "^kitsune:"]), key) or not self.sampled():
            return
        key = grouped(self.options.get("groups", {"^job-exceptions:.*": "job-exceptions:*"}), key)
        self.pulse.record("cache_hit" if action == "hit" else "cache_miss", key).count().sampled(self.scale)


class Flush(Recorder):
    """Commands and scheduled tasks have no request to end: their entries are handed over when they finish."""

    name = "flush"

    def register(self) -> None:
        from kitsune.console.kernel import ConsoleKernel
        from kitsune.scheduling.schedule import ScheduledEvent

        self._tap(ConsoleKernel.taps, self.on_finished)
        self._tap(ScheduledEvent.taps, self.on_finished)

    async def on_finished(self, *_: Any) -> None:
        await self.pulse.digest()


class Queues(Recorder):
    name = "queues"

    def register(self) -> None:
        from kitsune.queue.events import JobFailed, JobProcessed, JobProcessing, JobQueued

        for event_class, label in ((JobQueued, "queued"), (JobProcessing, "processing"), (JobProcessed, "processed"), (JobFailed, "failed")):
            self._listen(event_class, self._handler(label))

    def _handler(self, label: str) -> Callable[[Any], Any]:
        async def handle(event: Any) -> None:
            if not self.sampled():
                return
            self.pulse.record(label, f"{event.connection}:{event.payload.get('queue') or 'default'}").count().sampled(self.scale)
            if label in ("processed", "failed"):
                await self.pulse.digest()

        return handle


class SystemReader:
    """Reads the machine's state. File and command access is isolated here so the parsers can be tested with captured output from any platform."""

    def read_file(self, path: str) -> str | None:
        try:
            with open(path, encoding="utf-8") as handle:
                return handle.read()
        except OSError:
            return None

    def run(self, *command: str) -> str | None:
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=5, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            return None

    def cpu_count(self) -> int:
        return os.cpu_count() or 1

    def load_average(self) -> float:
        return os.getloadavg()[0]

    def sleep(self, seconds: float) -> None:
        import time

        time.sleep(seconds)

    def cpu(self) -> int:
        """CPU use in percent: from /proc/stat where there is one (two samples), otherwise the load average relative to the number of cores."""
        before = self.read_file("/proc/stat")
        if before is not None:
            self.sleep(0.1)
            percent = cpu_from_proc_stat(before, self.read_file("/proc/stat") or before)
            if percent is not None:
                return percent
        return min(100, int(self.load_average() / self.cpu_count() * 100))

    def memory(self) -> tuple[int, int]:
        """``(used, total)`` in megabytes."""
        meminfo = self.read_file("/proc/meminfo")
        if meminfo is not None:
            return memory_from_meminfo(meminfo)
        total, stats = self.run("sysctl", "-n", "hw.memsize"), self.run("vm_stat")
        if total and stats:
            return memory_from_vm_stat(int(total.strip()), stats)
        return 0, 0

    def storage(self, directories: list[str]) -> list[dict[str, Any]]:
        out = []
        for directory in directories:
            try:
                usage = shutil.disk_usage(directory)
            except OSError:
                continue
            out.append({"directory": directory, "total": usage.total // 1_000_000, "used": usage.used // 1_000_000})
        return out


def cpu_from_proc_stat(before: str, after: str) -> int | None:
    def totals(text: str) -> tuple[int, int] | None:
        for line in text.splitlines():
            if line.startswith("cpu "):
                numbers = [int(n) for n in line.split()[1:]]
                return sum(numbers), numbers[3] + (numbers[4] if len(numbers) > 4 else 0)       # total, idle (+ iowait)
        return None

    a, b = totals(before), totals(after)
    if a is None or b is None or b[0] <= a[0]:
        return None
    return max(0, min(100, round((1 - (b[1] - a[1]) / (b[0] - a[0])) * 100)))


def memory_from_meminfo(text: str) -> tuple[int, int]:
    values = {line.split(":")[0]: int(line.split(":")[1].split()[0]) for line in text.splitlines() if ":" in line and line.split(":")[1].split()}
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", values.get("MemFree", 0))
    return (total - available) // 1024, total // 1024


def memory_from_vm_stat(total_bytes: int, text: str) -> tuple[int, int]:
    page = int(re.search(r"page size of (\d+) bytes", text).group(1)) if re.search(r"page size of (\d+) bytes", text) else 4096
    pages = {m.group(1): int(m.group(2)) for m in re.finditer(r"Pages ([\w ]+?):\s+(\d+)\.", text)}
    free = (pages.get("free", 0) + pages.get("inactive", 0) + pages.get("speculative", 0)) * page
    return max(0, total_bytes - free) // 1_000_000, total_bytes // 1_000_000


class Servers(Recorder):
    """Server health, recorded by ``shokunin pulse:check`` rather than by a request (it has no tap to listen to)."""

    name = "servers"

    def register(self) -> None:
        self.reader = SystemReader()

    def record(self) -> str:
        import time

        name = str(self.options.get("server_name") or socket.gethostname())
        key = slug(name)
        cpu, (used, total) = self.reader.cpu(), self.reader.memory()
        storage = self.reader.storage(list(self.options.get("directories", ["/"])))
        now = int(time.time())
        self.pulse.set("system", key, {"name": name, "cpu": cpu, "memory_used": used, "memory_total": total, "storage": storage}, now)
        self.pulse.record("cpu", key, cpu, now).avg().max().only_buckets()
        self.pulse.record("memory", key, used, now).avg().max().only_buckets()
        return key


ALL_RECORDERS: dict[str, type[Recorder]] = {cls.name: cls for cls in (SlowRequests, UserRequests, UserJobs, SlowQueries, SlowJobs, SlowOutgoingRequests, Exceptions, CacheInteractions, Queues, Servers)}
