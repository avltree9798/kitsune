"""Octane: a process manager for a warm, multi-worker application server, shared-memory tables and concurrent tasks.

Kitsune applications are ASGI and already stay loaded between requests; Octane adds what a production server needs around that: ``shokunin octane:start`` runs N worker
processes (uvicorn's supervisor, or Granian) with a request limit and optional file watching, ``octane:reload`` restarts the workers gracefully, ``octane:stop`` and
``octane:status`` do what they say, ``Octane.concurrently([...])`` runs tasks at the same time and ``Octane.table("name")`` is a table every worker can read and write.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import mmap
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from kitsune.foundation.provider import ServiceProvider

SLOT_HEADER = 1 + 2 + 4                      # in use, key length, payload length
MAX_KEY = 255


class OctaneError(RuntimeError):
    pass


class Table:
    """A fixed-size table in a memory-mapped file that every worker of this server shares. Rows are dicts of the declared columns (``string:N``, ``int``, ``float``)."""

    def __init__(self, path: Path, rows: int, columns: dict[str, str], row_bytes: int | None = None) -> None:
        self.path, self.rows, self.columns = path, rows, dict(columns)
        self.slot = SLOT_HEADER + MAX_KEY + (row_bytes or self._row_bytes(columns))
        self._file = None
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab"):
            pass
        with open(path, "r+b") as handle:
            if os.fstat(handle.fileno()).st_size < self.slot * rows:
                handle.truncate(self.slot * rows)
        self._handle = open(path, "r+b")
        self._map = mmap.mmap(self._handle.fileno(), self.slot * rows)

    @staticmethod
    def _row_bytes(columns: dict[str, str]) -> int:
        size = 0
        for kind in columns.values():
            size += (int(kind.split(":", 1)[1]) * 4 + 8) if kind.startswith("string:") else 32          # JSON text: generous per column
        return size + 2 + 4 * len(columns)

    # -- locking and slots ---------------------------------------------------------------------------------------------------------------------------
    def _lock(self) -> Any:
        fcntl.flock(self._handle, fcntl.LOCK_EX)
        return self

    def __enter__(self) -> "Table":
        return self._lock()

    def __exit__(self, *_: Any) -> None:
        fcntl.flock(self._handle, fcntl.LOCK_UN)

    @staticmethod
    def _hash(key: str) -> int:
        value = 1469598103934665603
        for byte in key.encode():
            value = ((value ^ byte) * 1099511628211) % (1 << 64)
        return value

    def _read(self, index: int) -> tuple[str, bytes] | None:
        offset = index * self.slot
        if self._map[offset] != 1:
            return None
        key_length = int.from_bytes(self._map[offset + 1:offset + 3], "little")
        payload_length = int.from_bytes(self._map[offset + 3:offset + 7], "little")
        start = offset + SLOT_HEADER
        return self._map[start:start + key_length].decode(), bytes(self._map[start + MAX_KEY:start + MAX_KEY + payload_length])

    def _find(self, key: str) -> tuple[int | None, int | None]:
        """(slot holding ``key``, first free slot on its probe path)."""
        free: int | None = None
        for step in range(self.rows):
            index = (self._hash(key) + step) % self.rows
            entry = self._read(index)
            if entry is None:
                return None, free if free is not None else index
            if entry[0] == key:
                return index, free
        return None, free

    def _write(self, index: int, key: str, payload: bytes) -> None:
        offset, encoded = index * self.slot, key.encode()
        start = offset + SLOT_HEADER
        self._map[offset] = 1
        self._map[offset + 1:offset + 3] = len(encoded).to_bytes(2, "little")
        self._map[offset + 3:offset + 7] = len(payload).to_bytes(4, "little")
        self._map[start:start + len(encoded)] = encoded
        self._map[start + MAX_KEY:start + MAX_KEY + len(payload)] = payload

    # -- the API ---------------------------------------------------------------------------------------------------------------------------------------
    def _clean(self, row: dict[str, Any]) -> dict[str, Any]:
        unknown = set(row) - set(self.columns)
        if unknown:
            raise OctaneError(f"The table has no column(s) {sorted(unknown)}.")
        out: dict[str, Any] = {}
        for column, kind in self.columns.items():
            value = row.get(column)
            if kind == "int":
                out[column] = int(value or 0)
            elif kind == "float":
                out[column] = float(value or 0)
            else:
                text = "" if value is None else str(value)
                out[column] = text[:int(kind.split(":", 1)[1])]                   # strings are cut to their declared length, as in a fixed-size table
        return out

    def set(self, key: str, row: dict[str, Any]) -> None:
        if not key or len(key.encode()) > MAX_KEY:
            raise OctaneError(f"A table key must be 1 to {MAX_KEY} bytes.")
        payload = json.dumps(self._clean(row), separators=(",", ":")).encode()
        if len(payload) > self.slot - SLOT_HEADER - MAX_KEY:
            raise OctaneError("The row does not fit in a table slot.")
        with self:
            found, free = self._find(key)
            target = found if found is not None else free
            if target is None:
                raise OctaneError(f"The table is full ({self.rows} rows).")
            self._write(target, key, payload)

    def get(self, key: str, column: str | None = None) -> Any:
        with self:
            found, _ = self._find(key)
            entry = self._read(found) if found is not None else None
        if entry is None:
            return None
        row = json.loads(entry[1])
        return row[column] if column else row

    def exists(self, key: str) -> bool:
        return self.get(key) is not None

    def delete(self, key: str) -> bool:
        with self:
            found, _ = self._find(key)
            if found is None:
                return False
            self._rehash_after_removal(found)
            return True

    def _rehash_after_removal(self, index: int) -> None:
        """Open addressing: take the row out, then reinsert the ones that followed it in the probe run so lookups still find them."""
        self._map[index * self.slot] = 0
        following = []
        cursor = (index + 1) % self.rows
        while cursor != index:
            entry = self._read(cursor)
            if entry is None:
                break
            following.append(entry)
            self._map[cursor * self.slot] = 0
            cursor = (cursor + 1) % self.rows
        for key, payload in following:
            _, free = self._find(key)
            assert free is not None
            self._write(free, key, payload)

    def increment(self, key: str, column: str, by: int | float = 1) -> int | float:
        with self:
            found, free = self._find(key)
            row = json.loads(self._read(found)[1]) if found is not None else {c: 0 if k != "string" and not k.startswith("string") else "" for c, k in self.columns.items()}
            row[column] = row.get(column, 0) + by
            self._write(found if found is not None else free, key, json.dumps(self._clean(row), separators=(",", ":")).encode())
        return row[column]

    def decrement(self, key: str, column: str, by: int | float = 1) -> int | float:
        return self.increment(key, column, -by)

    def count(self) -> int:
        with self:
            return sum(1 for i in range(self.rows) if self._map[i * self.slot] == 1)

    def all(self) -> dict[str, dict[str, Any]]:
        with self:
            entries = [self._read(i) for i in range(self.rows)]
        return {entry[0]: json.loads(entry[1]) for entry in entries if entry is not None}

    def clear(self) -> None:
        with self:
            for index in range(self.rows):
                self._map[index * self.slot] = 0

    def close(self) -> None:
        self._map.close()
        self._handle.close()


class Octane:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.tables: dict[str, Table] = {}
        self.listeners: dict[str, list[Callable[..., Any]]] = {"worker_starting": [], "request_terminated": [], "worker_stopping": []}

    # -- tables ------------------------------------------------------------------------------------------------------------------------------------------
    def table(self, name: str) -> Table:
        if name not in self.tables:
            declared = (self.app.make("config").get("octane.tables", {}) or {}).get(name)
            if declared is None:
                raise OctaneError(f"The table [{name}] is not declared in octane.tables.")
            path = Path(self.app.base_path("storage", "framework", "octane", f"{name}.table"))
            self.tables[name] = Table(path, int(declared.get("rows", 1000)), declared["columns"], declared.get("row_bytes"))
        return self.tables[name]

    # -- tasks -------------------------------------------------------------------------------------------------------------------------------------------
    async def concurrently(self, tasks: dict[str, Callable[..., Any]] | list[Callable[..., Any]], timeout_ms: int = 3000) -> Any:
        """Run callables (sync ones in threads, coroutine functions as tasks) at the same time and return their results in order (or by key for a dict)."""
        items = list(tasks.items()) if isinstance(tasks, dict) else list(enumerate(tasks))

        async def one(function: Callable[..., Any]) -> Any:
            if asyncio.iscoroutinefunction(function):
                return await function()
            result = await asyncio.to_thread(function)
            return await result if asyncio.iscoroutine(result) else result

        try:
            results = await asyncio.wait_for(asyncio.gather(*[one(f) for _, f in items]), timeout_ms / 1000)
        except asyncio.TimeoutError:
            raise OctaneError(f"The tasks did not finish within {timeout_ms} ms.") from None
        return dict(zip((k for k, _ in items), results)) if isinstance(tasks, dict) else list(results)

    # -- hooks ---------------------------------------------------------------------------------------------------------------------------------------------
    def listen(self, event: str, callback: Callable[..., Any]) -> None:
        if event not in self.listeners:
            raise OctaneError(f"Unknown Octane event [{event}]; use one of: {', '.join(self.listeners)}.")
        self.listeners[event].append(callback)

    async def fire(self, event: str) -> None:
        import inspect

        for callback in list(self.listeners[event]):
            result = callback(self.app)
            if inspect.isawaitable(result):
                await result


class FlushAfterRequest:
    """Under Octane, what belongs to one request must not outlive it: listeners run after every response (and Context is emptied)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Any, *params: str) -> Any:
        try:
            return await next(request)
        finally:
            from kitsune.support.context import Context

            Context.flush()
            await self.app.make("octane").fire("request_terminated")


# -- server management -----------------------------------------------------------------------------------------------------------------------------------
def state_file(app: Any) -> Path:
    return Path(app.base_path("storage", "logs", "octane-server-state.json"))


def read_state(app: Any) -> dict[str, Any] | None:
    file = state_file(app)
    if not file.is_file():
        return None
    state = json.loads(file.read_text())
    try:
        os.kill(int(state["pid"]), 0)
    except (OSError, ValueError):
        file.unlink(missing_ok=True)
        return None
    return state


def commands() -> list[type]:
    from kitsune.console.command import Command

    class OctaneStart(Command):
        signature = ("octane:start {--host=127.0.0.1} {--port=8000} {--workers=2 : Worker processes (auto: one per CPU)} {--max-requests=500 : Requests a worker serves before it is replaced} "
                     "{--watch : Restart workers when files change} {--server=uvicorn : uvicorn or granian} {--app=bootstrap.app:app : The ASGI application}")
        description = "Start the Octane server"
        boots_services = False
        own_loop = True

        def handle(self) -> int:  # type: ignore[override]
            if read_state(self.app) is not None:
                self.error("Octane is already running.")
                return 1
            host, port = self.option("host"), int(self.option("port"))
            workers = os.cpu_count() or 1 if self.option("workers") == "auto" else int(self.option("workers"))
            server = self.option("server")
            base = self.app.base_path()
            os.chdir(base)
            if base not in sys.path:
                sys.path.insert(0, base)
            if server == "granian":
                return self._granian(host, port, workers)
            if server != "uvicorn":
                self.error(f"Unknown server [{server}]; use uvicorn or granian.")
                return 1
            import uvicorn
            from uvicorn.supervisors import ChangeReload, Multiprocess

            config = uvicorn.Config(self.option("app"), host=host, port=port, workers=workers, limit_max_requests=int(self.option("max-requests")) or None,
                                    reload=bool(self.option("watch")), reload_dirs=[base] if self.option("watch") else None, log_level="info", env_file=None)
            state = state_file(self.app)
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps({"pid": os.getpid(), "host": host, "port": port, "workers": workers, "server": "uvicorn"}))
            self.info(f"Octane server started: http://{host}:{port} with {workers} worker(s). Press Ctrl+C to stop.")
            sock = config.bind_socket()
            try:
                if config.should_reload:
                    ChangeReload(config, target=uvicorn.Server(config).run, sockets=[sock]).run()
                else:
                    Multiprocess(config, sockets=[sock]).run()
            finally:
                state.unlink(missing_ok=True)
            return 0

        def _granian(self, host: str, port: int, workers: int) -> int:
            import shutil

            binary = shutil.which("granian")
            if binary is None:
                self.error("Granian is not installed: pip install granian")
                return 1
            command = [binary, "--interface", "asgi", "--host", host, "--port", str(port), "--workers", str(workers), "--backlog", "1024"]
            if self.option("max-requests") != "0":
                command += ["--workers-lifetime", "3600"]
            if self.option("watch"):
                command.append("--reload")
            state = state_file(self.app)
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps({"pid": os.getpid(), "host": host, "port": port, "workers": workers, "server": "granian"}))
            try:
                return subprocess.call([*command, str(self.option("app"))])
            finally:
                state.unlink(missing_ok=True)

    class OctaneReload(Command):
        signature = "octane:reload"
        description = "Gracefully restart the Octane workers (so they load new code)"
        boots_services = False

        async def handle(self) -> int:
            state = read_state(self.app)
            if state is None:
                self.error("Octane is not running.")
                return 1
            os.kill(int(state["pid"]), signal.SIGHUP)
            self.info("Octane workers are reloading.")
            return 0

    class OctaneStop(Command):
        signature = "octane:stop"
        description = "Stop the Octane server"
        boots_services = False

        async def handle(self) -> int:
            state = read_state(self.app)
            if state is None:
                self.error("Octane is not running.")
                return 1
            os.kill(int(state["pid"]), signal.SIGTERM)
            for _ in range(100):  # pragma: no branch  (running out of patience means the server is hung)
                await asyncio.sleep(0.1)
                if read_state(self.app) is None:
                    break
            self.info("Octane server stopped.")
            return 0

    class OctaneStatus(Command):
        signature = "octane:status"
        description = "Show whether the Octane server is running"
        boots_services = False

        async def handle(self) -> int:
            state = read_state(self.app)
            if state is None:
                self.line("Octane server is not running.")
                return 1
            try:
                with socket.create_connection((state["host"], int(state["port"])), timeout=1):
                    reachable = True
            except OSError:
                reachable = False
            self.line(f"Octane server is running (pid {state['pid']}, {state['server']}, {state['workers']} worker(s)) at http://{state['host']}:{state['port']}"
                      + ("" if reachable else " but not accepting connections yet."))
            return 0

    return [OctaneStart, OctaneReload, OctaneStop, OctaneStatus]


class OctaneServiceProvider(ServiceProvider):
    def register(self) -> None:
        config = self.app.make("config")
        if not config.has("octane.tables"):
            config.set("octane.tables", {})
        self.app.singleton("octane", lambda c: Octane(c))
        self.app.alias("octane", Octane)
        self.app.make("middleware.registry").prepend(FlushAfterRequest)

    async def startup(self) -> None:
        await self.app.make("octane").fire("worker_starting")

    async def shutdown(self) -> None:
        octane = self.app.make("octane")
        await octane.fire("worker_stopping")
        for table in octane.tables.values():
            table.close()
        octane.tables.clear()


__all__ = ["Octane", "OctaneError", "OctaneServiceProvider", "Table", "commands"]
