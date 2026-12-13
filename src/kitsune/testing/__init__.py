"""Testing toolkit: an async HTTP client against your app plus Laravel-style assertions."""

from __future__ import annotations

import asyncio
import json as _json
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from urllib.parse import urlparse

import httpx

from kitsune.support.helpers import data_get

_MISSING = object()


class TestResponse:
    __test__ = False  # not a pytest class

    def __init__(self, response: httpx.Response) -> None:
        self.response = response

    # -- passthroughs -------------------------------------------------------------------------
    @property
    def status_code(self) -> int:
        return self.response.status_code

    @property
    def text(self) -> str:
        return self.response.text

    @property
    def headers(self) -> httpx.Headers:
        return self.response.headers

    def json(self, key: str | None = None, default: Any = None) -> Any:
        data = self.response.json()
        return data if key is None else data_get(data, key, default)

    # -- status ----------------------------------------------------------------------------------
    def assert_status(self, status: int) -> "TestResponse":
        assert self.status_code == status, f"Expected status {status}, got {self.status_code}.\n{self.text[:800]}"
        return self

    def assert_ok(self) -> "TestResponse":
        return self.assert_status(200)

    def assert_created(self) -> "TestResponse":
        return self.assert_status(201)

    def assert_no_content(self, status: int = 204) -> "TestResponse":
        return self.assert_status(status)

    def assert_not_found(self) -> "TestResponse":
        return self.assert_status(404)

    def assert_forbidden(self) -> "TestResponse":
        return self.assert_status(403)

    def assert_unauthorised(self) -> "TestResponse":
        return self.assert_status(401)

    def assert_unprocessable(self) -> "TestResponse":
        return self.assert_status(422)

    def assert_successful(self) -> "TestResponse":
        assert 200 <= self.status_code < 300, f"Expected a 2xx status, got {self.status_code}.\n{self.text[:800]}"
        return self

    def assert_redirect(self, to: str | None = None) -> "TestResponse":
        assert self.status_code in (301, 302, 303, 307, 308), f"Expected a redirect, got {self.status_code}."
        if to is not None:
            loc = self.headers.get("location", "")
            actual = urlparse(loc).path or loc
            want = urlparse(to).path or to
            assert actual == want or loc == to, f"Expected redirect to [{to}], got [{loc}]."
        return self

    # -- body ---------------------------------------------------------------------------------------
    def assert_see(self, text: str) -> "TestResponse":
        assert text in self.text, f"Did not find [{text}] in the response."
        return self

    def assert_dont_see(self, text: str) -> "TestResponse":
        assert text not in self.text, f"Unexpectedly found [{text}] in the response."
        return self

    def assert_header(self, name: str, value: str | None = None) -> "TestResponse":
        assert name.lower() in self.headers, f"Header [{name}] is missing."
        if value is not None:
            assert self.headers[name] == value, f"Header [{name}] is [{self.headers[name]}], expected [{value}]."
        return self

    def assert_json(self, expected: Any) -> "TestResponse":
        _assert_subset(expected, self.json(), "$")
        return self

    def assert_exact_json(self, expected: Any) -> "TestResponse":
        assert self.json() == expected, f"JSON mismatch.\nExpected: {expected}\nActual:   {self.json()}"
        return self

    def assert_json_path(self, path: str, expected: Any) -> "TestResponse":
        actual = self.json(path, _MISSING)
        assert actual is not _MISSING, f"Path [{path}] not found in JSON: {self.text[:500]}"
        assert actual == expected, f"At [{path}] expected {expected!r}, got {actual!r}."
        return self

    def assert_json_count(self, count: int, key: str | None = None) -> "TestResponse":
        data = self.json(key)
        assert len(data) == count, f"Expected {count} items, got {len(data)}."
        return self

    def assert_json_structure(self, structure: list[Any], data: Any = _MISSING) -> "TestResponse":
        data = self.json() if data is _MISSING else data
        for item in structure:
            if isinstance(item, dict):
                for key, sub in item.items():
                    if key == "*":
                        for el in data:
                            self.assert_json_structure(sub, el)
                    else:
                        assert key in data, f"Missing key [{key}] in {data!r}"
                        self.assert_json_structure(sub, data[key])
            else:
                assert item in data, f"Missing key [{item}] in {data!r}"
        return self

    def assert_json_validation_errors(self, *fields: str) -> "TestResponse":
        self.assert_unprocessable()
        errors = self.json("errors", {})
        for f in fields:
            assert f in errors, f"Expected a validation error for [{f}]; got errors for {list(errors)}."
        return self

    def assert_json_missing_validation_errors(self, *fields: str) -> "TestResponse":
        errors = self.json("errors", {}) or {}
        for f in fields:
            assert f not in errors, f"Unexpected validation error for [{f}]."
        return self


def _assert_subset(expected: Any, actual: Any, path: str) -> None:
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"At {path}: expected an object, got {actual!r}"
        for k, v in expected.items():
            assert k in actual, f"At {path}: missing key [{k}] (have {list(actual)})"
            _assert_subset(v, actual[k], f"{path}.{k}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(actual) >= len(expected), f"At {path}: expected list {expected!r}, got {actual!r}"
        for i, v in enumerate(expected):
            _assert_subset(v, actual[i], f"{path}[{i}]")
    else:
        assert actual == expected, f"At {path}: expected {expected!r}, got {actual!r}"


class TestClient:
    __test__ = False

    def __init__(self, app: Any, follow_redirects: bool = False) -> None:
        self.app = app
        self._headers: dict[str, str] = {}
        self._client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", follow_redirects=follow_redirects
        )

    # -- configuration ----------------------------------------------------------------------------
    def with_header(self, name: str, value: str) -> "TestClient":
        self._headers[name] = value
        return self

    def with_headers(self, headers: dict[str, str]) -> "TestClient":
        self._headers.update(headers)
        return self

    def with_token(self, token: str) -> "TestClient":
        return self.with_header("Authorization", f"Bearer {token}")

    def acting_as(self, user: Any, guard: str | None = None) -> "TestClient":
        self.app.make("auth").acting_as(user, guard)
        return self

    # -- requests -------------------------------------------------------------------------------------
    async def request(self, method: str, uri: str, *, json: Any = None, data: Any = None, files: Any = None, content: Any = None,
                      params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> TestResponse:
        h = {**self._headers, **(headers or {})}
        resp = await self._client.request(method, uri, json=json, data=data, files=files, content=content, params=params, headers=h)
        return TestResponse(resp)

    async def get(self, uri: str, **kw: Any) -> TestResponse:
        return await self.request("GET", uri, **kw)

    async def post(self, uri: str, data: Any = None, **kw: Any) -> TestResponse:
        return await self.request("POST", uri, data=data, **kw)

    async def put(self, uri: str, data: Any = None, **kw: Any) -> TestResponse:
        return await self.request("PUT", uri, data=data, **kw)

    async def patch(self, uri: str, data: Any = None, **kw: Any) -> TestResponse:
        return await self.request("PATCH", uri, data=data, **kw)

    async def delete(self, uri: str, **kw: Any) -> TestResponse:
        return await self.request("DELETE", uri, **kw)

    # JSON variants send ``Accept: application/json`` (so errors come back as JSON) and a JSON body.
    async def get_json(self, uri: str, **kw: Any) -> TestResponse:
        return await self.request("GET", uri, headers={"Accept": "application/json", **kw.pop("headers", {})}, **kw)

    async def post_json(self, uri: str, data: Any = None, **kw: Any) -> TestResponse:
        return await self.request("POST", uri, json=data if data is not None else {}, headers={"Accept": "application/json", **kw.pop("headers", {})}, **kw)

    async def put_json(self, uri: str, data: Any = None, **kw: Any) -> TestResponse:
        return await self.request("PUT", uri, json=data if data is not None else {}, headers={"Accept": "application/json", **kw.pop("headers", {})}, **kw)

    async def patch_json(self, uri: str, data: Any = None, **kw: Any) -> TestResponse:
        return await self.request("PATCH", uri, json=data if data is not None else {}, headers={"Accept": "application/json", **kw.pop("headers", {})}, **kw)

    async def delete_json(self, uri: str, **kw: Any) -> TestResponse:
        return await self.request("DELETE", uri, headers={"Accept": "application/json", **kw.pop("headers", {})}, **kw)

    # -- websockets -----------------------------------------------------------------------------------------------------
    def websocket(self, path: str, headers: dict[str, str] | None = None) -> "WebSocketConnection":
        """``async with client.websocket("/chat/1") as ws:`` drives the ASGI app in-process (cookies and default headers apply)."""
        merged = {**self._headers, **(headers or {})}
        cookies = "; ".join(f"{k}={v}" for k, v in self._client.cookies.items())
        if cookies and "cookie" not in {k.lower() for k in merged}:
            merged["Cookie"] = cookies
        return WebSocketConnection(self.app, path, merged)

    # -- middleware, session, seeding, console -------------------------------------------------------------------------
    def without_middleware(self, *names: Any) -> "TestClient":
        """Skip the named route/group middleware (``"csrf"``, ``"throttle"``, ...); with no arguments, all route middleware."""
        self.app.make("middleware.registry").disable(*names)
        return self

    def with_middleware(self) -> "TestClient":
        self.app.make("middleware.registry").enable_all()
        return self

    def follow_redirects(self, follow: bool = True) -> "TestClient":
        self._client.follow_redirects = follow
        return self

    async def with_session(self, data: dict[str, Any]) -> "TestClient":
        """Start the next requests with this session data already in place (as if an earlier request had stored it)."""
        mgr = self.app.make("session")
        store = mgr.build()
        await store.start()
        store.put(data)
        await store.save()
        name = mgr.config.get("cookie", "kitsune_session")
        if mgr.config.get("driver") == "cookie":
            import base64

            self.set_cookie(f"{name}_data", self.app.make("crypt").encrypt_string(base64.urlsafe_b64encode(_json.dumps(store.attributes).encode()).decode()))
        else:
            self.set_cookie(name, self.app.make("crypt").encrypt_string(mgr.sign(store.id)))
        return self

    async def seed(self, seeder: str | None = None) -> None:
        from kitsune.console.commands.database import run_seeder

        await run_seeder(self.app, seeder)

    async def shokunin(self, command: str, *argv: str) -> "ConsoleResult":
        """Run a console command inside the running application: ``(await client.shokunin("route:list")).assert_see("/up")``."""
        import io

        from kitsune.console.command import Output

        out = Output(io.StringIO(), colour=False)
        code = await self.app.make("console").run([command, *argv], out)
        return ConsoleResult(code, out.stream.getvalue())

    # -- database assertions ----------------------------------------------------------------------------------------------
    def _table(self, target: Any, connection: str | None) -> tuple[Any, str]:
        if isinstance(target, str):
            return self.app.make("db").table(target, connection), target
        return target.query, getattr(target, "__table__", str(target))

    async def assert_database_has(self, table: Any, data: dict[str, Any], connection: str | None = None) -> None:
        q, name = self._table(table, connection)
        for k, v in data.items():
            q = q.where(k, v)
        assert await q.count() > 0, f"Unable to find a row in [{name}] matching {data}."

    async def assert_database_missing(self, table: Any, data: dict[str, Any], connection: str | None = None) -> None:
        q, name = self._table(table, connection)
        for k, v in data.items():
            q = q.where(k, v)
        assert await q.count() == 0, f"Found an unexpected row in [{name}] matching {data}."

    async def assert_database_count(self, table: Any, count: int, connection: str | None = None) -> None:
        q, name = self._table(table, connection)
        actual = await q.count()
        assert actual == count, f"Expected {count} rows in [{name}], found {actual}."

    async def assert_database_empty(self, table: Any, connection: str | None = None) -> None:
        await self.assert_database_count(table, 0, connection)

    async def assert_model_exists(self, model: Any) -> None:
        assert await type(model).where(model.get_key_name(), model.get_key()).count() > 0, f"The {type(model).__name__} [{model.get_key()}] does not exist."

    async def assert_model_missing(self, model: Any) -> None:
        assert await type(model).where(model.get_key_name(), model.get_key()).count() == 0, f"The {type(model).__name__} [{model.get_key()}] still exists."

    async def assert_soft_deleted(self, target: Any, data: dict[str, Any] | None = None) -> None:
        q, name = (self.app.make("db").table(target), target) if isinstance(target, str) else (type(target).with_trashed().where(target.get_key_name(), target.get_key()), type(target).__name__)
        for k, v in (data or {}).items():
            q = q.where(k, v)
        assert await q.where_not_null("deleted_at").count() > 0, f"[{name}] has no soft-deleted row matching {data or ''}."

    async def assert_not_soft_deleted(self, target: Any, data: dict[str, Any] | None = None) -> None:
        q, name = (self.app.make("db").table(target), target) if isinstance(target, str) else (type(target).with_trashed().where(target.get_key_name(), target.get_key()), type(target).__name__)
        for k, v in (data or {}).items():
            q = q.where(k, v)
        assert await q.where_null("deleted_at").count() > 0, f"[{name}] has no non-deleted row matching {data or ''}."

    # -- cookies --------------------------------------------------------------------------------------
    def cookie(self, name: str) -> str | None:
        """The cookie exactly as the browser holds it (encrypted, if ``EncryptCookies`` is active)."""
        return self._client.cookies.get(name)

    def plain_cookie(self, name: str) -> str | None:
        """The cookie's value after decryption, as the application sees it."""
        raw = self.cookie(name)
        if raw is None:
            return None
        from kitsune.support.crypt import DecryptException

        try:
            return self.app.make("crypt").decrypt_string(raw)
        except DecryptException:
            return raw

    def set_cookie(self, name: str, value: str) -> "TestClient":
        self._client.cookies.delete(name)                  # replace, never duplicate: a stale copy under another domain/path would still be sent
        self._client.cookies.set(name, value)
        return self

    def forget_cookie(self, name: str) -> "TestClient":
        self._client.cookies.delete(name)
        return self

    # -- session inspection --------------------------------------------------------------------------------
    async def session(self) -> dict[str, Any]:
        """The server-side session of this client (works with every session driver)."""
        import inspect

        mgr = self.app.make("session")
        name = mgr.config.get("cookie", "kitsune_session")
        if mgr.config.get("driver") == "cookie":
            import base64

            raw = base64.urlsafe_b64decode((self.plain_cookie(f"{name}_data") or "").encode()).decode()
        else:
            sid = mgr.unsign(self.plain_cookie(name))
            raw = mgr.handler().read(sid) if sid else ""
            raw = await raw if inspect.isawaitable(raw) else raw
        return _json.loads(raw) if raw else {}

    async def assert_session_has(self, key: str, value: Any = _MISSING) -> None:
        data = await self.session()
        got = data_get(data, key, _MISSING)
        assert got is not _MISSING, f"Session is missing [{key}]. Keys: {list(data)}"
        if value is not _MISSING:
            assert got == value, f"Session [{key}] is {got!r}, expected {value!r}."

    async def assert_session_has_errors(self, *fields: str) -> None:
        errors = ((await self.session()).get("errors") or {}).get("default", {})
        assert errors, "Session has no validation errors."
        for f in fields:
            assert f in errors, f"Session has no error for [{f}]; has {list(errors)}."

    async def aclose(self) -> None:
        await self._client.aclose()


class ConsoleResult:
    def __init__(self, exit_code: int, output: str) -> None:
        self.exit_code, self.output = exit_code, output

    def assert_exit_code(self, code: int) -> "ConsoleResult":
        assert self.exit_code == code, f"Expected exit code {code}, got {self.exit_code}.\n{self.output}"
        return self

    def assert_successful(self) -> "ConsoleResult":
        return self.assert_exit_code(0)

    def assert_failed(self) -> "ConsoleResult":
        assert self.exit_code != 0, f"Expected a failing exit code.\n{self.output}"
        return self

    def assert_see(self, text: str) -> "ConsoleResult":
        assert text in self.output, f"Did not find [{text}] in the output:\n{self.output}"
        return self

    def assert_dont_see(self, text: str) -> "ConsoleResult":
        assert text not in self.output, f"Unexpectedly found [{text}] in the output."
        return self


class WebSocketRejected(Exception):
    """The server closed the connection before accepting it (the handshake was refused)."""

    def __init__(self, code: int) -> None:
        super().__init__(f"WebSocket handshake rejected with close code {code}")
        self.code = code


class WebSocketSession:
    def __init__(self, to_app: "asyncio.Queue[dict[str, Any]]", from_app: "asyncio.Queue[dict[str, Any]]", task: "asyncio.Task[Any]") -> None:
        self._to_app, self._from_app, self._task = to_app, from_app, task
        self.closed_by_server: int | None = None
        self.subprotocol: str | None = None

    async def send_text(self, data: str) -> None:
        await self._to_app.put({"type": "websocket.receive", "text": data})

    async def send_bytes(self, data: bytes) -> None:
        await self._to_app.put({"type": "websocket.receive", "bytes": data})

    async def send_json(self, data: Any) -> None:
        await self.send_text(_json.dumps(data))

    async def _next(self, timeout: float) -> dict[str, Any]:
        message = await asyncio.wait_for(self._from_app.get(), timeout)
        if message["type"] == "websocket.close":
            self.closed_by_server = message.get("code", 1000)
            from kitsune.http.websocket import WebSocketDisconnect

            raise WebSocketDisconnect(self.closed_by_server, message.get("reason"))
        return message

    async def receive_text(self, timeout: float = 2.0) -> str:
        m = await self._next(timeout)
        return m["text"] if m.get("text") is not None else m["bytes"].decode()

    async def receive_bytes(self, timeout: float = 2.0) -> bytes:
        m = await self._next(timeout)
        return m["bytes"] if m.get("bytes") is not None else m["text"].encode()

    async def receive_json(self, timeout: float = 2.0) -> Any:
        return _json.loads(await self.receive_text(timeout))

    async def expect_no_message(self, wait: float = 0.15) -> None:
        try:
            await self._next(wait)
        except asyncio.TimeoutError:
            return
        raise AssertionError("Received an unexpected WebSocket message.")

    async def close(self, code: int = 1000) -> None:
        if not self._task.done():
            await self._to_app.put({"type": "websocket.disconnect", "code": code})
            await asyncio.wait_for(self._task, 5)


class WebSocketConnection:
    def __init__(self, app: Any, path: str, headers: dict[str, str]) -> None:
        self.app, self.path, self.headers = app, path, headers
        self._session: WebSocketSession | None = None

    async def __aenter__(self) -> WebSocketSession:
        from urllib.parse import urlsplit

        parts = urlsplit(self.path)
        scope = {
            "type": "websocket", "path": parts.path, "raw_path": parts.path.encode(), "query_string": parts.query.encode(), "root_path": "",
            "scheme": "ws", "server": ("testserver", 80), "client": ("127.0.0.1", 50001), "subprotocols": [],
            "headers": [(b"host", b"testserver")] + [(k.lower().encode(), v.encode()) for k, v in self.headers.items() if k.lower() != "host"]
                       + ([(b"host", self.headers["Host"].encode())] if "Host" in self.headers else []),
        }
        if "Host" in self.headers:
            scope["headers"] = [(k, v) for k, v in scope["headers"] if not (k == b"host" and v == b"testserver")]
        to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        await to_app.put({"type": "websocket.connect"})
        task = asyncio.ensure_future(self.app(scope, to_app.get, from_app.put))
        session = WebSocketSession(to_app, from_app, task)
        first = await asyncio.wait_for(from_app.get(), 5)
        if first["type"] == "websocket.close":
            await asyncio.wait_for(task, 5)
            raise WebSocketRejected(first.get("code", 1000))
        session.subprotocol = first.get("subprotocol")
        self._session = session
        return session

    async def __aexit__(self, *exc: Any) -> None:
        if self._session is not None:
            await self._session.close()


_MIGRATED: dict[tuple[Any, ...], tuple[tuple[str, ...], frozenset[str]]] = {}


def _server_key(app: Any) -> tuple[Any, ...] | None:
    """Identify a real database server (MySQL/PostgreSQL/file-backed SQLite). In-memory databases are per application, so they are always built fresh."""
    config = app.make("config")
    name = config.get("database.default")
    cfg = config.get(f"database.connections.{name}", {}) or {}
    database = str(cfg.get("database", ""))
    if cfg.get("driver") == "sqlite" and database in ("", ":memory:"):
        return None
    return (cfg.get("driver"), cfg.get("host"), cfg.get("port"), database)


async def truncate_all(app: Any) -> None:
    """Empty every table (except ``migrations``) and restart identity columns: much faster than dropping and re-migrating on MySQL/PostgreSQL."""
    from kitsune.console.commands.database import _quote

    db, schema = app.make("db"), app.make("schema")
    conn = db.connection()
    dialect = conn.grammar.__class__.__name__
    tables = [t for t in await schema.get_tables() if t != "migrations" and not t.startswith("sqlite_")]
    q = "`" if dialect == "MySQLGrammar" else '"'
    tables = [t for t in tables if await conn.fetch_one(f"SELECT 1 AS present FROM {q}{t}{q} LIMIT 1")]          # most tables are untouched by a test: leave them alone
    if not tables:
        return
    if dialect == "MySQLGrammar":  # pragma: no cover - exercised by the MySQL job of the CI matrix
        async with db.transaction() as pinned:
            await pinned.execute("SET FOREIGN_KEY_CHECKS = 0")
            try:
                for t in tables:
                    await pinned.execute(f"TRUNCATE TABLE {_quote(t, mysql=True)}")
            finally:
                await pinned.execute("SET FOREIGN_KEY_CHECKS = 1")
    elif dialect == "SQLiteGrammar":
        await conn.execute("PRAGMA foreign_keys = OFF")
        try:
            for t in tables:
                await conn.execute(f"DELETE FROM {_quote(t)}")
            if await conn.fetch_one("SELECT name FROM sqlite_master WHERE name = 'sqlite_sequence'"):  # pragma: no branch  # only exists once an autoincrement table has been used
                await conn.execute("DELETE FROM sqlite_sequence")
        finally:
            await conn.execute("PRAGMA foreign_keys = ON")
    else:  # pragma: no cover - exercised by the PostgreSQL job of the CI matrix
        await conn.execute("TRUNCATE " + ", ".join(_quote(t) for t in tables) + " RESTART IDENTITY CASCADE")


async def refresh_database(app: Any) -> None:
    """Give the test a pristine, fully migrated database.

    The first call per server drops everything and migrates (``migrate:fresh``). Later calls only truncate, as long as the schema is still what the migrations
    produce (same migration files, every migration recorded, every table present); anything else falls back to the full rebuild.
    """
    from kitsune.console.commands.database import drop_all_tables, make_runner, merged_migration_path

    await app.ensure_started()
    key = _server_key(app)
    files = tuple(sorted(p.name for p in Path(merged_migration_path(app)).glob("*.py") if not p.name.startswith("_")))
    known = _MIGRATED.get(key) if key is not None else None
    if known is not None and known[0] == files:
        status = await make_runner(app).status()
        recorded = [m for m in status["migrations"] if m["ran"]]
        tables = set(await app.make("schema").get_tables())
        if len(recorded) == len(files) and len(status["migrations"]) == len(files) and known[1] <= tables:
            await truncate_all(app)
            return
    await drop_all_tables(app)
    await make_runner(app).run()
    if key is not None:
        _MIGRATED[key] = (files, frozenset(await app.make("schema").get_tables()))


@asynccontextmanager
async def make_client(app: Any, migrate: bool = True, follow_redirects: bool = False) -> AsyncIterator[TestClient]:
    """``async with make_client(app) as client:`` — starts the app, optionally migrates, cleans up afterwards."""
    await app.ensure_started()
    if migrate:
        await refresh_database(app)
    client = TestClient(app, follow_redirects)
    try:
        yield client
    finally:
        app.make("auth")._acting_as.clear()
        await client.aclose()
        await app.shutdown()


__all__ = ["ConsoleResult", "TestClient", "TestResponse", "WebSocketConnection", "WebSocketRejected", "WebSocketSession", "make_client", "refresh_database"]
