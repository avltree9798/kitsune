"""``Http``: an outbound HTTP client (Laravel's ``Http`` facade) with retries, JSON helpers and a test fake."""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import time
from typing import Any, Callable

import httpx

from kitsune.support.taps import Taps


class RequestException(Exception):
    def __init__(self, response: "HttpResponse") -> None:
        super().__init__(f"HTTP request returned status code {response.status}:\n{response.text[:500]}")
        self.response = response


class StrayRequestException(RuntimeError):
    pass


class HttpResponse:
    def __init__(self, response: httpx.Response) -> None:
        self._r = response

    @property
    def status(self) -> int:
        return self._r.status_code

    @property
    def text(self) -> str:
        return self._r.text

    @property
    def body(self) -> bytes:
        return self._r.content

    @property
    def headers(self) -> httpx.Headers:
        return self._r.headers

    def header(self, name: str, default: str | None = None) -> str | None:
        return self._r.headers.get(name, default)

    def json(self, key: str | None = None, default: Any = None) -> Any:
        from kitsune.support.helpers import data_get

        data = self._r.json()
        return data if key is None else data_get(data, key, default)

    def ok(self) -> bool:
        return self.status == 200

    def successful(self) -> bool:
        return 200 <= self.status < 300

    def failed(self) -> bool:
        return self.status >= 400

    def redirect(self) -> bool:
        return 300 <= self.status < 400

    def client_error(self) -> bool:
        return 400 <= self.status < 500

    def server_error(self) -> bool:
        return self.status >= 500

    def throw(self) -> "HttpResponse":
        if self.failed():
            raise RequestException(self)
        return self

    def throw_if(self, condition: bool | Callable[["HttpResponse"], bool]) -> "HttpResponse":
        if (condition(self) if callable(condition) else condition) and self.failed():
            raise RequestException(self)
        return self

    def on_error(self, callback: Callable[["HttpResponse"], Any]) -> "HttpResponse":
        if self.failed():
            callback(self)
        return self


class PendingRequest:
    def __init__(self, manager: "HttpClient") -> None:
        self.manager = manager
        self._base: str | None = None
        self._headers: dict[str, str] = {}
        self._timeout: float = 30
        self._retries, self._sleep, self._retry_when = 1, 0.0, None
        self._throw = False
        self._auth: Any = None
        self._body_kind = "json"
        self._follow = True

    # -- configuration (all chainable) -------------------------------------------------------------------------------------
    def base_url(self, url: str) -> "PendingRequest":
        self._base = url.rstrip("/")
        return self

    def with_headers(self, headers: dict[str, str]) -> "PendingRequest":
        self._headers.update(headers)
        return self

    def with_header(self, name: str, value: str) -> "PendingRequest":
        self._headers[name] = value
        return self

    def with_token(self, token: str, kind: str = "Bearer") -> "PendingRequest":
        return self.with_header("Authorization", f"{kind} {token}")

    def with_basic_auth(self, username: str, password: str) -> "PendingRequest":
        self._auth = (username, password)
        return self

    def accept_json(self) -> "PendingRequest":
        return self.with_header("Accept", "application/json")

    def as_form(self) -> "PendingRequest":
        self._body_kind = "form"
        return self

    def as_json(self) -> "PendingRequest":
        self._body_kind = "json"
        return self

    def timeout(self, seconds: float) -> "PendingRequest":
        self._timeout = seconds
        return self

    def without_redirecting(self) -> "PendingRequest":
        self._follow = False
        return self

    def retry(self, times: int, sleep_ms: int = 0, when: Callable[[Exception | HttpResponse], bool] | None = None, throw: bool = True) -> "PendingRequest":
        self._retries, self._sleep, self._retry_when, self._throw = max(1, times), sleep_ms / 1000, when, throw
        return self

    def throw(self) -> "PendingRequest":
        self._throw = True
        return self

    # -- verbs ------------------------------------------------------------------------------------------------------------------
    async def get(self, url: str, query: dict[str, Any] | None = None) -> HttpResponse:
        return await self.send("GET", url, params=query)

    async def head(self, url: str, query: dict[str, Any] | None = None) -> HttpResponse:
        return await self.send("HEAD", url, params=query)

    async def post(self, url: str, data: Any = None) -> HttpResponse:
        return await self.send("POST", url, data=data)

    async def put(self, url: str, data: Any = None) -> HttpResponse:
        return await self.send("PUT", url, data=data)

    async def patch(self, url: str, data: Any = None) -> HttpResponse:
        return await self.send("PATCH", url, data=data)

    async def delete(self, url: str, data: Any = None) -> HttpResponse:
        return await self.send("DELETE", url, data=data)

    # -- the request -----------------------------------------------------------------------------------------------------------------
    def _target(self, url: str) -> str:
        return url if url.startswith(("http://", "https://")) or not self._base else f"{self._base}/{url.lstrip('/')}"

    async def send(self, method: str, url: str, params: dict[str, Any] | None = None, data: Any = None) -> HttpResponse:
        target = self._target(url)
        limit, attempt = max(1, self._retries), 0
        while True:
            attempt += 1
            try:
                response = await self.manager._request(self, method, target, params, data)
            except httpx.TransportError as exc:
                if (self._retry_when and not self._retry_when(exc)) or attempt >= limit:
                    raise
            else:
                retryable = response.server_error() if self._retry_when is None else self._retry_when(response)
                if not (retryable and response.failed() and attempt < limit):
                    if self._throw:
                        response.throw()
                    return response
            if self._sleep:
                await asyncio.sleep(self._sleep)


class HttpClient:
    """The ``Http`` facade root. ``fake()`` swaps real network access for canned responses."""

    taps = Taps()          # (method, url, response | None, error | None, milliseconds): outgoing requests, for recording tools such as Telescope and Pulse

    def __init__(self, app: Any = None) -> None:
        self.app = app
        self._fakes: list[tuple[str, Any]] | None = None
        self.recorded: list[tuple[str, str, dict[str, Any], Any]] = []
        self._prevent_stray = False

    def _pending(self) -> PendingRequest:
        return PendingRequest(self)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._pending(), name)

    async def _request(self, pending: PendingRequest, method: str, url: str, params: dict[str, Any] | None, data: Any) -> HttpResponse:
        started = time.perf_counter()
        error: BaseException | None = None
        response: HttpResponse | None = None
        try:
            response = await self._send(pending, method, url, params, data)
            return response
        except BaseException as exc:
            error = exc
            raise
        finally:
            if HttpClient.taps:
                await HttpClient.taps.emit(method, url, response, error, (time.perf_counter() - started) * 1000)

    async def _send(self, pending: PendingRequest, method: str, url: str, params: dict[str, Any] | None, data: Any) -> HttpResponse:
        kwargs: dict[str, Any] = {"params": params, "headers": pending._headers, "auth": pending._auth}
        if data is not None and method != "GET":
            kwargs["data" if pending._body_kind == "form" else "json"] = data
        if self._fakes is not None:
            self.recorded.append((method, url, dict(pending._headers), data))
            return await self._fake_response(method, url, kwargs)
        async with httpx.AsyncClient(timeout=pending._timeout, follow_redirects=pending._follow) as client:
            return HttpResponse(await client.request(method, url, **kwargs))

    # -- fake ------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def response(body: Any = None, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
        if isinstance(body, (dict, list)):
            return httpx.Response(status, json=body, headers=headers)
        return httpx.Response(status, content=(body or "").encode() if isinstance(body, str) or body is None else body, headers=headers)

    @staticmethod
    def sequence(*responses: httpx.Response) -> "ResponseSequence":
        return ResponseSequence(list(responses))

    def fake(self, patterns: dict[str, Any] | None = None) -> "HttpClient":
        """``Http.fake({"api.example.com/*": Http.response({...}), "*": Http.response("", 404)})``; unmatched URLs get 200 ``{}``."""
        self._fakes = list((patterns or {}).items())
        self.recorded = []
        return self

    def prevent_stray_requests(self) -> "HttpClient":
        self._prevent_stray = True
        return self

    async def _fake_response(self, method: str, url: str, kwargs: dict[str, Any]) -> HttpResponse:
        bare = url.split("://", 1)[-1]
        for pattern, answer in self._fakes or []:
            if fnmatch.fnmatchcase(bare, pattern.split("://", 1)[-1]) or fnmatch.fnmatchcase(url, pattern):
                if isinstance(answer, ResponseSequence):
                    answer = answer.next()
                elif callable(answer):
                    headers = dict(kwargs["headers"])
                    if kwargs.get("auth"):                    # show a callback the same Authorization header a real request would carry
                        request_with_auth = httpx.Request(method, url)
                        next(httpx.BasicAuth(*kwargs["auth"]).auth_flow(request_with_auth))
                        headers["Authorization"] = request_with_auth.headers["Authorization"]
                    request = httpx.Request(method, url, headers=headers, json=kwargs.get("json"), data=kwargs.get("data"))
                    answer = answer(request)
                    answer = await answer if inspect.isawaitable(answer) else answer
                return HttpResponse(answer)
        if self._prevent_stray:
            raise StrayRequestException(f"Attempted request to [{url}] without a matching fake.")
        return HttpResponse(httpx.Response(200, json={}))

    def assert_sent(self, callback: Callable[[str, str, dict[str, Any], Any], bool] | str | None = None) -> None:
        if callback is None:
            assert self.recorded, "No HTTP requests were sent."
        elif isinstance(callback, str):
            assert any(fnmatch.fnmatchcase(u.split("://", 1)[-1], callback.split("://", 1)[-1]) for _, u, _, _ in self.recorded), f"No request matching [{callback}] was sent."
        else:
            assert any(callback(*r) for r in self.recorded), "No matching HTTP request was sent."

    def assert_sent_count(self, count: int) -> None:
        assert len(self.recorded) == count, f"Expected {count} HTTP requests, {len(self.recorded)} were sent."

    def assert_nothing_sent(self) -> None:
        assert not self.recorded, f"{len(self.recorded)} HTTP requests were sent unexpectedly."

    async def pool(self, calls: list[Any]) -> list[Any]:
        """Run several requests concurrently: ``await Http.pool([Http.get(a), Http.get(b)])`` (results keep their order)."""
        return list(await asyncio.gather(*calls))


class ResponseSequence:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self.responses, self._fallback = responses, httpx.Response(200, json={})
        self._i = 0

    def when_empty(self, response: httpx.Response) -> "ResponseSequence":
        self._fallback = response
        return self

    def next(self) -> httpx.Response:
        if self._i < len(self.responses):
            self._i += 1
            return self.responses[self._i - 1]
        return self._fallback
