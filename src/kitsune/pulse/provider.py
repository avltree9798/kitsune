from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from kitsune.foundation.provider import ServiceProvider

DEFAULT_RECORDERS: dict[str, Any] = {
    "servers": {"server_name": None, "directories": ["/"]},
    "user_requests": {"sample_rate": 1, "ignore": ["^/pulse"]},
    "user_jobs": {"sample_rate": 1},
    "slow_requests": {"threshold": 1000, "sample_rate": 1, "ignore": ["^/pulse"]},
    "slow_queries": {"threshold": 1000, "sample_rate": 1, "location": True},
    "slow_jobs": {"threshold": 1000, "sample_rate": 1},
    "slow_outgoing_requests": {"threshold": 1000, "sample_rate": 1, "groups": {}},
    "exceptions": {"sample_rate": 1, "location": True},
    "cache_interactions": {"sample_rate": 1},
    "queues": {"sample_rate": 1},
}


class RecordRequests:
    """Opens a buffer for the request, lets the request recorders look at the finished response, and hands everything over after the response has been sent."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Any, *params: str) -> Any:
        pulse = self.app.make("pulse")
        path = request.path()
        prefix = str(pulse.setting("path", "pulse")).strip("/")
        if not pulse.enabled() or path.strip("/") == prefix or path.strip("/").startswith(prefix + "/"):
            return await next(request)
        from kitsune.pulse import _BUFFER

        token = pulse.begin()
        buffer = _BUFFER.get()
        started = time.perf_counter()
        try:
            response = await next(request)
        except BaseException:
            await pulse.finish(token)
            raise
        milliseconds = (time.perf_counter() - started) * 1000
        for recorder in pulse.recorders:
            if hasattr(recorder, "on_request"):
                result = recorder.on_request(request, response, milliseconds)
                if hasattr(result, "__await__"):
                    await result
        _BUFFER.reset(token)

        async def flush() -> None:                                       # after the response has been sent
            await pulse.digest(buffer)

        request.state.deferred = [*getattr(request.state, "deferred", []), flush]
        return response


def _commands() -> list[type]:
    from kitsune.console.command import Command
    from kitsune.pulse import seconds

    async def restart_requested(app: Any, since: float) -> bool:
        stamp = await app.make("cache").store().get("pulse:restart")
        return stamp is not None and float(stamp) > since

    class PulseCheck(Command):
        signature = "pulse:check {--interval=15 : Seconds between checks} {--once : Record once and exit}"
        description = "Take server measurements (run this on every server you want to see)"

        async def handle(self) -> int:
            import asyncio

            pulse = self.app.make("pulse")
            servers = next((r for r in pulse.recorders if r.name == "servers"), None)
            if servers is None:
                self.error("The [servers] recorder is not enabled in config/pulse.")
                return 1
            started = time.time()
            while True:
                key = servers.record()
                await pulse.digest()
                if self.option("once"):
                    self.info(f"Recorded {key}.")
                    return 0
                await asyncio.sleep(float(self.option("interval")))
                if await restart_requested(self.app, started):
                    return 0

    class PulseWork(Command):
        signature = "pulse:work {--stop-when-empty : Exit once the stream is drained}"
        description = "Move entries from the Redis ingest stream into the database"

        async def handle(self) -> int:
            started = time.time()
            written = await self.app.make("pulse").work(bool(self.option("stop-when-empty")), 1000, lambda: restart_requested(self.app, started))
            self.info(f"{written} items written.")
            return 0

    class PulseRestart(Command):
        signature = "pulse:restart"
        description = "Tell running pulse:check and pulse:work processes to exit so a supervisor can restart them"

        async def handle(self) -> int:
            await self.app.make("cache").store().forever("pulse:restart", str(time.time()))
            self.info("Broadcasting Pulse restart signal.")
            return 0

    class PulsePurge(Command):
        signature = "pulse:purge"
        description = "Delete Pulse data older than the retention period"

        async def handle(self) -> int:
            removed = await self.app.make("pulse").storage().trim(seconds(self.app.make("config").get("pulse.ingest.trim.keep", "7 days")))
            self.info(f"{removed} rows purged.")
            return 0

    class PulseClear(Command):
        signature = "pulse:clear"
        description = "Delete all Pulse data"

        async def handle(self) -> int:
            await self.app.make("pulse").storage().purge()
            self.info("Pulse data cleared.")
            return 0

    return [PulseCheck, PulseWork, PulseRestart, PulsePurge, PulseClear]


class PulseServiceProvider(ServiceProvider):
    ignore_migrations = False

    def register(self) -> None:
        from kitsune.pulse import Pulse

        config = self.app.make("config")
        for key, default in (("enabled", True), ("path", "pulse"), ("middleware", ["web"]), ("connection", None), ("migrations", True),
                             ("ingest", {"driver": "storage", "trim": {"keep": "7 days"}, "redis": {"connection": "default", "stream": "kitsune:pulse", "chunk": 1000, "maxlen": 100000}}),
                             ("recorders", {name: dict(options) for name, options in DEFAULT_RECORDERS.items()})):
            if not config.has(f"pulse.{key}"):
                config.set(f"pulse.{key}", default)
        self.app.singleton("pulse", lambda c: Pulse(c))
        self.app.alias("pulse", Pulse)
        self.app.make("middleware.registry").append(RecordRequests)
        self.commands(_commands())

    def boot(self) -> None:
        from kitsune.pulse.dashboard import register_routes
        from kitsune.pulse.recorders import Flush

        pulse = self.app.make("pulse")
        if not self.ignore_migrations and self.app.make("config").get("pulse.migrations", True):
            self.load_migrations_from(str(Path(__file__).parent / "migrations"))
        pulse.register_recorders()
        flush = Flush(pulse)
        flush.register()
        pulse.recorders.append(flush)
        register_routes(self.app)

    async def shutdown(self) -> None:
        pulse = self.app.make("pulse")
        await pulse.digest()
        pulse.release()
