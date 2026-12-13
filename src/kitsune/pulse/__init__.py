"""Pulse: application metrics at a glance. Recorders listen to the framework's observation taps and turn what happens (slow requests, slow queries, exceptions, queue
throughput, cache hits, who uses the app, how the servers are doing) into entries that are aggregated into time buckets and shown on a dashboard.

Register ``kitsune.pulse.PulseServiceProvider``, run the migrations, and (for servers) run ``shokunin pulse:check``. With ``pulse.ingest.driver`` set to ``redis`` the
application only appends to a Redis stream and ``shokunin pulse:work`` writes the database, keeping the database off the request path.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import re
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from kitsune.pulse.storage import AGGREGATES, INTERVALS, DatabaseStorage, Entry, Value

_BUFFER: contextvars.ContextVar["Buffer | None"] = contextvars.ContextVar("pulse_buffer", default=None)
_QUIET: contextvars.ContextVar[bool] = contextvars.ContextVar("pulse_quiet", default=False)


class Buffer:
    def __init__(self, owner: Any = None) -> None:
        self.owner = owner                                   # the taps are process-wide: only the Pulse that opened a buffer may fill it
        self.entries: list[Entry] = []
        self.values: list[Value] = []
        self.lazy: list[Callable[[], Any]] = []


_DURATION = re.compile(r"^\s*(\d+)\s*(second|minute|hour|day|week)s?\s*$", re.I)
_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}


def seconds(spec: Any) -> int:
    """``"7 days"``, ``"90 minutes"`` or a number of seconds."""
    if isinstance(spec, (int, float)):
        return int(spec)
    match = _DURATION.match(str(spec))
    if match is None:
        raise ValueError(f"Cannot read [{spec}] as a duration; use e.g. '7 days'.")
    return int(match.group(1)) * _UNITS[match.group(2).lower()]


class Pulse:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.recorders: list[Any] = []
        self.recording = True
        self._global = Buffer(self)
        self._filters: list[Callable[[Entry], bool]] = []
        self._auth: Callable[..., Any] | None = None
        self._user_resolver: Callable[[list[Any]], Any] | None = None
        self.failures: list[str] = []
        self._ingesting = asyncio.Lock()                                  # one hand-over at a time: concurrent writers of the same buckets only fight each other

    # -- configuration -------------------------------------------------------------------------------------------------------------------
    def setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"pulse.{key}", default)

    def enabled(self) -> bool:
        return bool(self.setting("enabled", True)) and self.recording and not _QUIET.get()

    def filter(self, callback: Callable[[Entry], bool]) -> None:
        """Decide per entry whether it is kept: ``Pulse.filter(lambda e: e.type != "cache_hit")``."""
        self._filters.append(callback)

    def auth(self, callback: Callable[..., Any]) -> None:
        self._auth = callback

    async def authorised(self, user: Any) -> bool:
        if self._auth is None:
            return self.app.environment("local") is True
        result = self._auth(user)
        return bool(await result if inspect.isawaitable(result) else result)

    def storage(self) -> DatabaseStorage:
        return DatabaseStorage(self.app)

    def users(self, resolver: Callable[[list[Any]], Any]) -> None:
        """Teach the dashboard how to turn user ids into ``{"id", "name", "extra"}`` rows."""
        self._user_resolver = resolver

    async def resolve_users(self, ids: list[Any]) -> list[dict[str, Any]]:
        if not ids:
            return []
        if self._user_resolver is not None:
            result = self._user_resolver(ids)
            return list(await result if inspect.isawaitable(result) else result)
        path = self.app.make("config").get("auth.providers.users.model")
        if not path:
            return [{"id": i, "name": str(i), "extra": ""} for i in ids]
        from kitsune.support.helpers import import_string

        model = import_string(path) if isinstance(path, str) else path
        keys = [int(i) if str(i).isdigit() else i for i in ids]                                               # ids come back from storage as text; numeric keys must be numbers on PostgreSQL
        found = {str(u.get_key()): u for u in await model.where_in("id", keys).get()}
        return [{"id": i, "name": getattr(found.get(str(i)), "name", None) or str(i), "extra": getattr(found.get(str(i)), "email", "") or ""} for i in ids]

    # -- recording -----------------------------------------------------------------------------------------------------------------------
    def _buffer(self) -> Buffer:
        buffer = _BUFFER.get()
        return buffer if buffer is not None and buffer.owner is self else self._global

    def record(self, type_: str, key: str, value: float | None = None, timestamp: int | None = None) -> Entry:
        """Add an entry (aggregate it with ``.count()``, ``.max()``...). When recording is off the entry is returned but never stored, so chaining always works."""
        entry = Entry(type_, key, value, timestamp)
        if self.enabled():
            self._buffer().entries.append(entry)
        return entry

    def set(self, type_: str, key: str, value: Any, timestamp: int | None = None) -> None:
        """Remember the latest value for a type and key (replaced on every write), e.g. the state of a server."""
        if self.enabled():
            self._buffer().values.append(Value(type_, key, value if isinstance(value, str) else json.dumps(value, default=str), timestamp))

    def lazy(self, callback: Callable[[], Any]) -> None:
        """Run ``callback`` at digest time, when it may ``record`` things that are costly to compute during the request."""
        if self.enabled():
            self._buffer().lazy.append(callback)

    @contextmanager
    def ignore(self) -> Iterator[None]:
        """Nothing recorded inside the block."""
        token = _QUIET.set(True)
        try:
            yield
        finally:
            _QUIET.reset(token)

    def begin(self) -> contextvars.Token:
        return _BUFFER.set(Buffer(self))

    def current(self) -> Buffer:
        return self._buffer()

    async def finish(self, token: contextvars.Token | None = None) -> int:
        buffer = _BUFFER.get()
        if token is not None:
            _BUFFER.reset(token)
        else:
            _BUFFER.set(None)
        return await self.digest(buffer if buffer is not None and buffer.owner is self else None)

    async def digest(self, buffer: Buffer | None = None) -> int:
        """Hand everything buffered to the ingest driver. Never raises: a monitoring tool must not take the application down."""
        buffer = buffer if buffer is not None else self._global
        lazies, buffer.lazy = buffer.lazy, []
        for callback in lazies:
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                self.failures.append(f"lazy: {exc}")
        entries, values = buffer.entries, buffer.values
        buffer.entries, buffer.values = [], []
        entries = [e for e in entries if all(f(e) for f in self._filters)]
        if not entries and not values:
            return 0
        quiet = _QUIET.set(True)                              # whatever the ingest itself does (queries, cache) is not worth recording
        try:
            async with self._ingesting:
                await self.ingest(entries, values)
            return len(entries) + len(values)
        except Exception as exc:
            self.failures.append(str(exc))
            return 0
        finally:
            _QUIET.reset(quiet)

    # -- ingest --------------------------------------------------------------------------------------------------------------------------
    async def ingest(self, entries: list[Entry], values: list[Value]) -> None:
        if self.setting("ingest.driver", "storage") == "redis":
            payload = json.dumps({"entries": [[e.type, e.key, e.value, e.timestamp, e.aggregates, e.keep_raw, e.scale] for e in entries],
                                  "values": [[v.type, v.key, v.value, v.timestamp] for v in values]})
            redis = self.app.make("redis").connection(self.setting("ingest.redis.connection", "default"))
            await redis.xadd(self.setting("ingest.redis.stream", "kitsune:pulse"), {"payload": payload}, maxlen=int(self.setting("ingest.redis.maxlen", 100000)), approximate=True)
            return
        await self.storage().store(entries, values)

    async def work(self, stop_when_empty: bool = False, block_ms: int = 1000, should_stop: Callable[[], Any] | None = None) -> int:
        """Move entries from the Redis stream into the database (the ``pulse:work`` loop). Returns how many items were written."""
        redis = self.app.make("redis").connection(self.setting("ingest.redis.connection", "default"))
        stream, chunk, written = self.setting("ingest.redis.stream", "kitsune:pulse"), int(self.setting("ingest.redis.chunk", 1000)), 0
        last = "0-0"
        while True:
            if should_stop is not None and await should_stop():
                return written
            batches = await redis.xread({stream: last}, count=chunk, block=None if stop_when_empty else block_ms)
            if not batches:
                if stop_when_empty:
                    return written
                continue
            for _, messages in batches:
                entries, values, ids = [], [], []
                for message_id, fields in messages:
                    ids.append(message_id)
                    data = json.loads(fields["payload"])
                    for type_, key, value, timestamp, aggregates, keep_raw, scale in data["entries"]:
                        entry = Entry(type_, key, value, timestamp)
                        entry.aggregates, entry.keep_raw, entry.scale = list(aggregates), bool(keep_raw), float(scale)
                        entries.append(entry)
                    values.extend(Value(t, k, v, ts) for t, k, v, ts in data["values"])
                await self.storage().store(entries, values)
                await redis.xdel(stream, *ids)
                written += len(entries) + len(values)
                last = ids[-1]

    def register_recorders(self) -> None:
        from kitsune.pulse.recorders import ALL_RECORDERS

        self.release()
        configured = self.setting("recorders", {}) or {}
        for name, recorder_class in ALL_RECORDERS.items():
            setting = configured.get(name, False)
            if setting is not False and setting is not None:         # ``True`` or a dict (even an empty one) enables a recorder with its defaults
                recorder = recorder_class(self, setting if isinstance(setting, dict) else {})
                recorder.register()
                self.recorders.append(recorder)

    def release(self) -> None:
        """The taps are process-wide, so a Pulse that is going away must stop listening."""
        for recorder in self.recorders:
            recorder.unregister()
        self.recorders = []


from kitsune.pulse.provider import PulseServiceProvider  # noqa: E402

__all__ = ["AGGREGATES", "Buffer", "DatabaseStorage", "Entry", "INTERVALS", "Pulse", "PulseServiceProvider", "Value", "seconds"]
