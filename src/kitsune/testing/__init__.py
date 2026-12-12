"""Testing toolkit: an async HTTP client against your app plus Laravel-style assertions."""

from __future__ import annotations

import json as _json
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


async def refresh_database(app: Any) -> None:
    """Drop every table and re-run the migrations (``migrate:fresh``)."""
    from kitsune.console.commands.database import drop_all_tables, make_runner

    await app.ensure_started()
    await drop_all_tables(app)
    await make_runner(app).run()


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


__all__ = ["TestClient", "TestResponse", "make_client", "refresh_database"]
