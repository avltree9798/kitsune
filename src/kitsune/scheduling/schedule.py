"""``Schedule``: define recurring tasks with Laravel's fluent frequency API."""

from __future__ import annotations

import asyncio
import datetime as _dt
import inspect
import time
import zoneinfo
from typing import Any, Callable

from kitsune.scheduling.cron import CronExpression
from kitsune.support.taps import Taps


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


def _hm(value: str) -> tuple[int, int]:
    h, _, m = value.partition(":")
    if not h.isdigit() or (m and not m.isdigit()) or not 0 <= int(h) <= 23 or not 0 <= int(m or 0) <= 59:
        raise ValueError(f"Invalid time [{value}]; use HH:MM.")
    return int(h), int(m or 0)


class ScheduledEvent:
    taps = Taps()          # (event, exception | None, milliseconds): task runs, for recording tools such as Telescope and Pulse

    def __init__(self, schedule: "Schedule", kind: str, target: Any, description: str) -> None:
        self.schedule, self.kind, self.target, self.description = schedule, kind, target, description
        self.expression = "* * * * *"
        self._filters: list[Callable[[], Any]] = []
        self._rejects: list[Callable[[], Any]] = []
        self._environments: list[str] = []
        self._tz: str | None = None
        self._overlap_minutes: int | None = None
        self._one_server = False
        self._background = False
        self._before: list[Callable[[], Any]] = []
        self._after: list[Callable[[], Any]] = []
        self._on_success: list[Callable[[], Any]] = []
        self._on_failure: list[Callable[[BaseException], Any]] = []
        self.last_exception: BaseException | None = None
        self._now = _dt.datetime.now()

    # -- frequency ---------------------------------------------------------------------------------------------------
    def cron(self, expression: str) -> "ScheduledEvent":
        CronExpression(expression)                       # validate eagerly
        self.expression = expression
        return self

    def _fields(self) -> list[str]:
        return self.expression.split()

    def _set(self, index: int, value: str) -> "ScheduledEvent":
        f = self._fields()
        f[index] = value
        return self.cron(" ".join(f))

    def every_minute(self) -> "ScheduledEvent": return self.cron("* * * * *")
    def every_two_minutes(self) -> "ScheduledEvent": return self.cron("*/2 * * * *")
    def every_three_minutes(self) -> "ScheduledEvent": return self.cron("*/3 * * * *")
    def every_four_minutes(self) -> "ScheduledEvent": return self.cron("*/4 * * * *")
    def every_five_minutes(self) -> "ScheduledEvent": return self.cron("*/5 * * * *")
    def every_ten_minutes(self) -> "ScheduledEvent": return self.cron("*/10 * * * *")
    def every_fifteen_minutes(self) -> "ScheduledEvent": return self.cron("*/15 * * * *")
    def every_thirty_minutes(self) -> "ScheduledEvent": return self.cron("0,30 * * * *")
    def hourly(self) -> "ScheduledEvent": return self.cron("0 * * * *")
    def hourly_at(self, minute: int) -> "ScheduledEvent": return self.cron(f"{int(minute)} * * * *")
    def every_two_hours(self) -> "ScheduledEvent": return self.cron("0 */2 * * *")
    def every_three_hours(self) -> "ScheduledEvent": return self.cron("0 */3 * * *")
    def every_four_hours(self) -> "ScheduledEvent": return self.cron("0 */4 * * *")
    def every_six_hours(self) -> "ScheduledEvent": return self.cron("0 */6 * * *")
    def daily(self) -> "ScheduledEvent": return self.cron("0 0 * * *")
    def weekly(self) -> "ScheduledEvent": return self.cron("0 0 * * 0")
    def monthly(self) -> "ScheduledEvent": return self.cron("0 0 1 * *")
    def quarterly(self) -> "ScheduledEvent": return self.cron("0 0 1 1-12/3 *")
    def yearly(self) -> "ScheduledEvent": return self.cron("0 0 1 1 *")

    def daily_at(self, time: str) -> "ScheduledEvent":
        h, m = _hm(time)
        return self.cron(f"{m} {h} * * *")

    at = daily_at

    def twice_daily(self, first: int = 1, second: int = 13) -> "ScheduledEvent":
        return self.cron(f"0 {first},{second} * * *")

    def weekly_on(self, day: int, time: str = "0:00") -> "ScheduledEvent":
        h, m = _hm(time)
        return self.cron(f"{m} {h} * * {day}")

    def monthly_on(self, day: int = 1, time: str = "0:00") -> "ScheduledEvent":
        h, m = _hm(time)
        return self.cron(f"{m} {h} {day} * *")

    def yearly_on(self, month: int, day: int = 1, time: str = "0:00") -> "ScheduledEvent":
        h, m = _hm(time)
        return self.cron(f"{m} {h} {day} {month} *")

    def days(self, *days: int) -> "ScheduledEvent":
        return self._set(4, ",".join(str(d) for d in days))

    def weekdays(self) -> "ScheduledEvent": return self._set(4, "1-5")
    def weekends(self) -> "ScheduledEvent": return self._set(4, "0,6")
    def sundays(self) -> "ScheduledEvent": return self._set(4, "0")
    def mondays(self) -> "ScheduledEvent": return self._set(4, "1")
    def tuesdays(self) -> "ScheduledEvent": return self._set(4, "2")
    def wednesdays(self) -> "ScheduledEvent": return self._set(4, "3")
    def thursdays(self) -> "ScheduledEvent": return self._set(4, "4")
    def fridays(self) -> "ScheduledEvent": return self._set(4, "5")
    def saturdays(self) -> "ScheduledEvent": return self._set(4, "6")

    # -- constraints -----------------------------------------------------------------------------------------------------
    def timezone(self, tz: str) -> "ScheduledEvent":
        zoneinfo.ZoneInfo(tz)                            # validate
        self._tz = tz
        return self

    def when(self, callback: Callable[[], Any] | bool) -> "ScheduledEvent":
        self._filters.append(callback if callable(callback) else (lambda v=callback: v))
        return self

    def skip(self, callback: Callable[[], Any] | bool) -> "ScheduledEvent":
        self._rejects.append(callback if callable(callback) else (lambda v=callback: v))
        return self

    def between(self, start: str, end: str) -> "ScheduledEvent":
        return self.when(lambda: self._within(start, end))

    def unless_between(self, start: str, end: str) -> "ScheduledEvent":
        return self.skip(lambda: self._within(start, end))

    def _within(self, start: str, end: str) -> bool:
        now = self._now.hour * 60 + self._now.minute
        a, b = _hm(start), _hm(end)
        lo, hi = a[0] * 60 + a[1], b[0] * 60 + b[1]
        return lo <= now <= hi if lo <= hi else now >= lo or now <= hi      # a window may wrap midnight

    def environments(self, *envs: str) -> "ScheduledEvent":
        self._environments.extend(e for item in envs for e in ([item] if isinstance(item, str) else item))
        return self

    def without_overlapping(self, expires_after_minutes: int = 1440) -> "ScheduledEvent":
        self._overlap_minutes = expires_after_minutes
        return self

    def on_one_server(self) -> "ScheduledEvent":
        self._one_server = True
        return self

    def run_in_background(self) -> "ScheduledEvent":
        self._background = True
        return self

    def name(self, description: str) -> "ScheduledEvent":
        self.description = description
        return self

    description_ = name

    def before(self, cb: Callable[[], Any]) -> "ScheduledEvent":
        self._before.append(cb)
        return self

    def after(self, cb: Callable[[], Any]) -> "ScheduledEvent":
        self._after.append(cb)
        return self

    then = after

    def on_success(self, cb: Callable[[], Any]) -> "ScheduledEvent":
        self._on_success.append(cb)
        return self

    def on_failure(self, cb: Callable[[BaseException], Any]) -> "ScheduledEvent":
        self._on_failure.append(cb)
        return self

    # -- evaluation -----------------------------------------------------------------------------------------------------------
    def local_time(self, now: _dt.datetime) -> _dt.datetime:
        if self._tz:
            aware = now if now.tzinfo else now.astimezone()
            return aware.astimezone(zoneinfo.ZoneInfo(self._tz)).replace(tzinfo=None)
        return now.replace(tzinfo=None) if now.tzinfo else now

    async def is_due(self, now: _dt.datetime, environment: str | None = None) -> bool:
        local = self.local_time(now)
        self._now = local
        if self._environments and environment not in self._environments:
            return False
        if not CronExpression(self.expression).matches(local):
            return False
        for f in self._filters:
            if not await _maybe(f()):
                return False
        for r in self._rejects:
            if await _maybe(r()):
                return False
        return True

    def next_due(self, after: _dt.datetime) -> _dt.datetime | None:
        return CronExpression(self.expression).next_run(self.local_time(after))

    def mutex_name(self) -> str:
        return f"schedule:{self.kind}:{self.description}:{self.expression}"

    async def run(self, app: Any, now: _dt.datetime) -> bool:
        """Run the event once. Returns False if a lock (overlap / one-server) said it should not run."""
        cache = app.make("cache").store()
        locks = []
        if self._one_server:
            slot = self.local_time(now).strftime("%Y%m%d%H%M")
            lock = cache.lock(f"{self.mutex_name()}:{slot}", 3600)
            if not await lock.acquire():
                return False
        if self._overlap_minutes is not None:
            lock = cache.lock(self.mutex_name(), self._overlap_minutes * 60)
            if not await lock.acquire():
                return False
            locks.append(lock)
        started = time.perf_counter()
        try:
            for cb in self._before:
                await _maybe(cb())
            await self._execute(app)
            for cb in self._on_success:
                await _maybe(cb())
            await ScheduledEvent.taps.emit(self, None, (time.perf_counter() - started) * 1000)
        except Exception as exc:
            self.last_exception = exc
            await ScheduledEvent.taps.emit(self, exc, (time.perf_counter() - started) * 1000)
            for cb in self._on_failure:
                await _maybe(cb(exc))
            if not self._on_failure:
                app.make("log").error(f"Scheduled task [{self.description}] failed: {exc}", exc_info=exc)
        finally:
            for lock in locks:
                await lock.release()
            for cb in self._after:
                await _maybe(cb())
        return True

    async def _execute(self, app: Any) -> None:
        if self.kind == "command":
            code = await app.make("console").call(self.target[0], None, self.target[1])
            if code != 0:
                raise RuntimeError(f"Command [{self.target[0]}] exited with code {code}.")
        elif self.kind == "job":
            from kitsune.queue.job import PendingDispatch

            pending = PendingDispatch(self.target[0])
            if self.target[1]:
                pending.on_queue(self.target[1])
            await pending
        elif self.kind == "exec":
            result = await app.make("process").run(self.target, shell=True)
            if not result.successful():
                raise RuntimeError(f"Command failed with exit code {result.exit_code}: {result.error_output.strip()}")
        else:
            await _maybe(self.target())


class Schedule:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.events: list[ScheduledEvent] = []

    def command(self, name: str, options: dict[str, Any] | None = None) -> ScheduledEvent:
        event = ScheduledEvent(self, "command", (name, options or {}), name)
        self.events.append(event)
        return event

    def call(self, callback: Callable[[], Any], description: str | None = None) -> ScheduledEvent:
        event = ScheduledEvent(self, "call", callback, description or getattr(callback, "__name__", "closure"))
        self.events.append(event)
        return event

    def job(self, job: Any, queue: str | None = None) -> ScheduledEvent:
        event = ScheduledEvent(self, "job", (job, queue), type(job).__name__)
        self.events.append(event)
        return event

    def exec(self, command: str) -> ScheduledEvent:
        event = ScheduledEvent(self, "exec", command, command)
        self.events.append(event)
        return event

    async def due_events(self, now: _dt.datetime) -> list[ScheduledEvent]:
        env = self.app.make("config").get("app.env")
        return [e for e in self.events if await e.is_due(now, env)]

    async def run_due(self, now: _dt.datetime | None = None) -> list[ScheduledEvent]:
        """Run everything due at ``now`` (default: the current time). Background events do not block the others."""
        now = now or _dt.datetime.now()
        ran: list[ScheduledEvent] = []
        background: list[asyncio.Task[bool]] = []
        for event in await self.due_events(now):
            if event._background:
                background.append(asyncio.ensure_future(event.run(self.app, now)))
                ran.append(event)
            elif await event.run(self.app, now):
                ran.append(event)
        if background:
            await asyncio.gather(*background)
        return ran
