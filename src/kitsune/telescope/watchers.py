"""One watcher per kind of entry. Each hooks a framework observation point (``Taps``) or event and records through ``Telescope.record``."""

from __future__ import annotations

import hashlib
import traceback
from typing import Any

from kitsune.telescope import redact, trim

IGNORED_CACHE_PREFIXES = ("telescope:", "horizon:", "pulse:", "lock:")
IGNORED_EVENT_MODULES = ("kitsune.telescope", "kitsune.queue.events", "kitsune.notifications", "kitsune.horizon", "kitsune.pulse")


class Watcher:
    name = "watcher"

    def __init__(self, telescope: Any, options: dict[str, Any] | None = None) -> None:
        self.telescope, self.options = telescope, options if isinstance(options, dict) else {}
        self.app = telescope.app
        self._registered: list[tuple[Any, Any]] = []

    def register(self) -> None:
        raise NotImplementedError

    def _tap(self, taps: Any, callback: Any) -> None:
        taps.add(callback)
        self._registered.append((taps, callback))

    def unregister(self) -> None:
        for taps, callback in self._registered:
            taps.remove(callback)
        self._registered.clear()


class QueryWatcher(Watcher):
    name = "queries"

    def register(self) -> None:
        from kitsune.database.manager import DatabaseManager

        self._tap(DatabaseManager.taps, self.on_query)

    def on_query(self, sql: str, bindings: list[Any], milliseconds: float, connection: str) -> None:
        if "telescope_" in sql:
            return
        slow = milliseconds >= float(self.options.get("slow", 100))
        digest = hashlib.md5(sql.encode()).hexdigest()
        self.telescope.record("query", {"connection": connection, "bindings": redact_bindings(bindings), "sql": sql, "time": round(milliseconds, 2), "slow": slow, "hash": digest},
                              ["slow"] if slow else [], digest)


def redact_bindings(bindings: list[Any]) -> list[Any]:
    return [trim(b, 200) if isinstance(b, str) else b for b in bindings]


class ExceptionWatcher(Watcher):
    name = "exceptions"

    def register(self) -> None:
        self.app.make("exception.handler").report(self.on_exception)

    def on_exception(self, exc: BaseException) -> None:
        frames = traceback.extract_tb(exc.__traceback__)
        last = frames[-1] if frames else None
        digest = hashlib.md5(f"{type(exc).__module__}.{type(exc).__name__}{last.filename if last else ''}{last.lineno if last else ''}".encode()).hexdigest()
        self.telescope.record("exception", {"class": f"{type(exc).__module__}.{type(exc).__name__}", "file": last.filename if last else None, "line": last.lineno if last else None,
                                            "message": str(exc), "trace": [{"file": f.filename, "line": f.lineno, "function": f.name} for f in frames], "context": {}},
                              [type(exc).__name__], digest)


class LogWatcher(Watcher):
    name = "logs"
    LEVELS = ["debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"]

    def register(self) -> None:
        from kitsune.log.manager import Channel

        self._tap(Channel.taps, self.on_log)

    def on_log(self, level: str, message: str, context: dict[str, Any] | None) -> None:
        minimum = str(self.options.get("level", "debug")).lower()
        if self.LEVELS.index(level) < (self.LEVELS.index(minimum) if minimum in self.LEVELS else 0):
            return
        self.telescope.record("log", {"level": level, "message": message, "context": context or {}})


class CacheWatcher(Watcher):
    name = "cache"

    def register(self) -> None:
        from kitsune.cache.repository import Repository

        self._tap(Repository.taps, self.on_cache)

    def on_cache(self, action: str, key: str, value: Any) -> None:
        if key.startswith(IGNORED_CACHE_PREFIXES):
            return
        kind = {"hit": "hit", "missed": "missed", "written": "set", "forgotten": "forget"}[action]
        content: dict[str, Any] = {"type": kind, "key": key}
        if kind in ("hit", "set"):
            content["value"] = trim(value, 1000)
        self.telescope.record("cache", content, [f"cache:{key}"])


class EventWatcher(Watcher):
    name = "events"

    def register(self) -> None:
        self._tap(self.app.make("events").taps, self.on_event)

    def on_event(self, event: Any, payload: tuple[Any, ...]) -> None:
        if isinstance(event, str):
            name, data = event, [trim(p, 300) for p in payload]
        else:
            if type(event).__module__.startswith(IGNORED_EVENT_MODULES):
                return
            name = f"{type(event).__module__}.{type(event).__name__}"
            data = {k: trim(v, 300) for k, v in vars(event).items() if not k.startswith("_")}
        self.telescope.record("event", {"name": name, "payload": data, "listeners": len(self.app.make("events")._matching(event)), "broadcast": bool(getattr(event, "should_broadcast", False))})


class ModelWatcher(Watcher):
    name = "models"

    def register(self) -> None:
        from kitsune.database.model import Model

        self._tap(Model.taps, self.on_model)

    def on_model(self, action: str, model: Any) -> None:
        if type(model).__name__.startswith("Telescope"):
            return
        hidden = {h.lower() for h in getattr(model, "__hidden__", []) or []} | self.telescope.hidden_parameters
        self.telescope.record("model", {"action": action, "model": f"{type(model).__module__}.{type(model).__name__}:{model.get_key()}", "attributes": redact(model.to_dict(), hidden)},
                              [f"{type(model).__name__}:{model.get_key()}"])


class JobWatcher(Watcher):
    name = "jobs"

    def register(self) -> None:
        from kitsune.queue.events import JobFailed, JobProcessed, JobProcessing, JobQueued

        events = self.app.make("events")
        for event_class, handler in ((JobQueued, self.on_queued), (JobProcessing, self.on_processing), (JobProcessed, self.on_processed), (JobFailed, self.on_failed)):
            events.listen(event_class, handler)

    @staticmethod
    def _content(event: Any, status: str) -> dict[str, Any]:
        payload = event.payload
        return {"status": status, "connection": event.connection, "queue": payload.get("queue"), "name": str(payload.get("job", "")).rsplit(":", 1)[-1], "tries": payload.get("tries"),
                "timeout": payload.get("timeout"), "data": trim(payload.get("data", {}), 2000), "job_id": payload.get("id"), "attempts": payload.get("attempts")}

    def on_queued(self, event: Any) -> None:
        self.telescope.record("job", self._content(event, "pending"), [str(event.payload.get("job", "")).rsplit(":", 1)[-1]])

    def on_processing(self, event: Any) -> None:
        self.telescope.begin()

    async def on_processed(self, event: Any) -> None:
        self.telescope.record("job", self._content(event, "processed"), [str(event.payload.get("job", "")).rsplit(":", 1)[-1]])
        await self.telescope.finish(None)

    async def on_failed(self, event: Any) -> None:
        content = {**self._content(event, "failed"), "exception": {"class": type(event.exception).__name__, "message": str(event.exception)} if event.exception else None}
        self.telescope.record("job", content, ["failed", str(event.payload.get("job", "")).rsplit(":", 1)[-1]])
        await self.telescope.finish(None)


class MailWatcher(Watcher):
    name = "mail"

    def register(self) -> None:
        from kitsune.mail.manager import MessageSent

        self.app.make("events").listen(MessageSent, self.on_sent)

    def on_sent(self, event: Any) -> None:
        message = event.message
        self.telescope.record("mail", {"mailable": f"{type(event.mailable).__module__}.{type(event.mailable).__name__}", "subject": message.subject, "from": str(message.from_ or ""),
                                       "to": list(message.to), "cc": list(message.cc), "bcc": list(message.bcc), "html": trim(message.html or "", 20000), "raw": trim(message.text or "", 5000)},
                              [*message.to, *message.cc, *message.bcc])


class NotificationWatcher(Watcher):
    name = "notifications"

    def register(self) -> None:
        from kitsune.notifications.manager import NotificationSent

        self.app.make("events").listen(NotificationSent, self.on_sent)

    def on_sent(self, event: Any) -> None:
        notifiable = event.notifiable
        self.telescope.record("notification", {"notification": f"{type(event.notification).__module__}.{type(event.notification).__name__}", "queued": bool(getattr(event.notification, "should_queue", False)),
                                               "notifiable": f"{type(notifiable).__name__}:{notifiable.get_key() if hasattr(notifiable, 'get_key') else ''}", "channel": event.channel,
                                               "response": trim(event.response, 500) if event.response is not None else None},
                              [event.channel])


class ScheduleWatcher(Watcher):
    name = "schedule"

    def register(self) -> None:
        from kitsune.scheduling.schedule import ScheduledEvent

        self._tap(ScheduledEvent.taps, self.on_run)

    async def on_run(self, event: Any, exception: BaseException | None, milliseconds: float) -> None:
        token = self.telescope.begin()
        self.telescope.record("schedule", {"command": event.description, "description": event.description, "expression": event.expression, "timezone": None,
                                           "output": str(exception) if exception else "", "exit_code": 1 if exception else 0, "time": round(milliseconds, 2)},
                              ["failed"] if exception else [])
        await self.telescope.finish(token)


class GateWatcher(Watcher):
    name = "gates"

    def register(self) -> None:
        self.app.make("gate").after(self.on_check)

    def on_check(self, user: Any, ability: str, result: bool, arguments: tuple[Any, ...]) -> None:
        self.telescope.record("gate", {"ability": ability, "result": "allowed" if result else "denied", "arguments": [describe(a) for a in arguments],
                                       "user": getattr(user, "id", None)}, [ability])
        return None


def describe(value: Any) -> str:
    if isinstance(value, type):
        return value.__name__
    if hasattr(value, "get_key"):
        return f"{type(value).__name__}:{value.get_key()}"
    return trim(repr(value), 200)


class CommandWatcher(Watcher):
    name = "commands"

    def register(self) -> None:
        from kitsune.console.kernel import ConsoleKernel

        self._tap(ConsoleKernel.taps, self.on_command)

    async def on_command(self, name: str, arguments: dict[str, Any], options: dict[str, Any], exit_code: int, milliseconds: float) -> None:
        if any(name.startswith(p) for p in self.options.get("ignore", ["telescope:"])):
            return
        token = self.telescope.begin()
        self.telescope.record("command", {"command": name, "exit_code": exit_code, "arguments": arguments, "options": options, "time": round(milliseconds, 2)}, [name])
        await self.telescope.finish(token)


class ClientRequestWatcher(Watcher):
    name = "client_requests"

    def register(self) -> None:
        from kitsune.client import HttpClient

        self._tap(HttpClient.taps, self.on_request)

    def on_request(self, method: str, url: str, response: Any, error: BaseException | None, milliseconds: float) -> None:
        content: dict[str, Any] = {"method": method, "uri": url, "duration": round(milliseconds, 2), "response_status": getattr(response, "status", None)}
        if response is not None:
            content["response"] = trim(response.body, 2000) if hasattr(response, "body") else None
        if error is not None:
            content["error"] = f"{type(error).__name__}: {error}"
        self.telescope.record("client_request", content, ["failed"] if error or (response is not None and response.failed()) else [])


class ViewWatcher(Watcher):
    name = "views"

    def register(self) -> None:
        from kitsune.view.factory import ViewFactory

        self._tap(ViewFactory.taps, self.on_view)

    def on_view(self, name: str, data: dict[str, Any]) -> None:
        self.telescope.record("view", {"name": name, "data": sorted(data)})


class RedisWatcher(Watcher):
    name = "redis"

    def register(self) -> None:
        from kitsune.support.redis import RedisManager

        self._tap(RedisManager.taps, self.on_command)

    def on_command(self, command: str, arguments: list[str], milliseconds: float, connection: str) -> None:
        self.telescope.record("redis", {"connection": connection, "command": " ".join([command, *[trim(a, 100) for a in arguments]]), "time": round(milliseconds, 2)})


class BatchWatcher(Watcher):
    name = "batches"

    def register(self) -> None:
        from kitsune.queue.batch import Batch

        self._tap(Batch.taps, self.on_batch)

    def on_batch(self, batch_id: str, meta: dict[str, Any]) -> None:
        self.telescope.record("batch", {"id": batch_id, "name": meta.get("name", ""), "total_jobs": meta.get("total"), "jobs": meta.get("jobs", []), "allow_failures": bool(meta.get("allow_failures"))})


class DumpWatcher(Watcher):
    name = "dumps"

    def register(self) -> None:
        return None

    def dump(self, value: Any) -> None:
        self.telescope.record("dump", {"dump": trim(repr(value), 5000)})


ALL_WATCHERS = {w.name: w for w in (QueryWatcher, ExceptionWatcher, LogWatcher, CacheWatcher, EventWatcher, ModelWatcher, JobWatcher, MailWatcher, NotificationWatcher, ScheduleWatcher, GateWatcher,
                                    CommandWatcher, ClientRequestWatcher, ViewWatcher, RedisWatcher, BatchWatcher, DumpWatcher)}
