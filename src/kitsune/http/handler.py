"""The exception handler: reports exceptions and renders them as responses."""

from __future__ import annotations

import html
import inspect
import traceback
from http import HTTPStatus
from typing import Any, Callable

from pyloquent.exceptions import ModelNotFoundException
from starlette.exceptions import HTTPException as StarletteHTTPException

from kitsune.http.exceptions import (
    AuthenticationException,
    HttpException,
    NotFoundHttpException,
    ValidationException,
)
from kitsune.http.response import BaseResponse, HTMLResponse, JsonResponse, Redirect, Response
from kitsune.http.websocket import WebSocketDisconnect


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Error"


class ExceptionHandler:
    dont_report: tuple[type[BaseException], ...] = (
        HttpException, ValidationException, AuthenticationException, ModelNotFoundException, WebSocketDisconnect,
    )

    def __init__(self, app: Any) -> None:
        self.app = app
        self._renderers: list[tuple[type[BaseException], Callable[..., Any]]] = []
        self._reporters: list[Callable[[BaseException], Any]] = []
        self._dont_report: list[type[BaseException]] = []

    # -- configuration (``with_exceptions``) ------------------------------------------------
    def render(self, exc_type: type[BaseException], callback: Callable[..., Any]) -> "ExceptionHandler":
        """Register ``callback(exc, request) -> Response | None`` for ``exc_type``."""
        self._renderers.append((exc_type, callback))
        return self

    render_using = render

    def report(self, callback: Callable[[BaseException], Any]) -> "ExceptionHandler":
        self._reporters.append(callback)
        return self

    def forget_reporter(self, callback: Callable[[BaseException], Any]) -> None:
        if callback in self._reporters:
            self._reporters.remove(callback)

    def dont_report_(self, *types: type[BaseException]) -> "ExceptionHandler":
        self._dont_report.extend(types)
        return self

    # -- reporting -----------------------------------------------------------------------------
    def should_report(self, exc: BaseException) -> bool:
        return not isinstance(exc, self.dont_report + tuple(self._dont_report))

    async def report_exception(self, exc: BaseException) -> None:
        if not self.should_report(exc):
            return
        for cb in self._reporters:
            r = cb(exc)
            if inspect.isawaitable(r):
                await r
        try:
            self.app.make("log").error(f"{type(exc).__name__}: {exc}", exc_info=exc)
        except Exception:  # logging must never mask the original error
            pass

    # -- rendering -------------------------------------------------------------------------------
    async def render_exception(self, request: Any, exc: Exception) -> Response:
        await self.report_exception(exc)
        try:
            return await self.render_response(request, exc)
        except Exception as inner:  # the renderer itself failed
            return self._fallback_500(inner)

    async def render_response(self, request: Any, exc: Exception) -> Response:
        for exc_type, cb in self._renderers:
            if isinstance(exc, exc_type):
                out = cb(exc, request)
                if inspect.isawaitable(out):
                    out = await out
                if out is not None:
                    return out if isinstance(out, BaseResponse) else JsonResponse(out)

        if isinstance(exc, WebSocketDisconnect):             # the client left: the normal end of a socket, not an error
            return Response(b"", 101)
        if isinstance(exc, StarletteHTTPException):         # raised by Starlette's own parsers (e.g. invalid multipart data)
            exc = HttpException(exc.status_code, str(exc.detail) if exc.detail != HTTPStatus(exc.status_code).phrase else "", dict(exc.headers or {}))
        if isinstance(exc, ModelNotFoundException):
            name = getattr(exc.model_class, "__name__", "resource")
            exc = NotFoundHttpException(f"No query results for model [{name}]" + (f" {exc.identifier}" if exc.identifier is not None else ""))
        if isinstance(exc, ValidationException):
            return self._invalid(request, exc)
        if isinstance(exc, AuthenticationException):
            return self._unauthenticated(request, exc)
        if isinstance(exc, HttpException):
            return self._http(request, exc)
        return self._server_error(request, exc)

    # -- specific renderers ------------------------------------------------------------------------
    def _invalid(self, request: Any, exc: ValidationException) -> Response:
        if request.expects_json() or not request.has_session():
            return JsonResponse({"message": exc.summary(), "errors": exc.errors.to_dict()}, exc.status)
        from kitsune.http.response import back

        target = exc.redirect_to
        resp = Redirect(target) if target else back()
        return resp.with_errors(exc.errors, exc.error_bag).with_input()

    def _unauthenticated(self, request: Any, exc: AuthenticationException) -> Response:
        if request.expects_json():
            return JsonResponse({"message": exc.args[0] if exc.args else "Unauthenticated."}, 401)
        router = self.app.make("router")
        target = exc.redirect_to or (router.url("login") if router.has_route("login") else None)
        if target is None:
            return JsonResponse({"message": "Unauthenticated."}, 401)
        if request.has_session() and request.method == "GET":
            request.session.put("url.intended", request.full_url())
        return Redirect(target)

    def _http(self, request: Any, exc: HttpException) -> Response:
        status = exc.status_code
        message = exc.message or _phrase(status)
        if request.expects_json():
            return JsonResponse({"message": message}, status, exc.headers)
        return self._html_error(status, message, exc.headers)

    def _server_error(self, request: Any, exc: Exception) -> Response:
        debug = bool(self.app.make("config").get("app.debug", False))
        if request.expects_json():
            if debug:
                tb = traceback.extract_tb(exc.__traceback__)
                return JsonResponse({
                    "message": str(exc) or type(exc).__name__,
                    "exception": f"{type(exc).__module__}.{type(exc).__name__}",
                    "file": tb[-1].filename if tb else None,
                    "line": tb[-1].lineno if tb else None,
                    "trace": [{"file": f.filename, "line": f.lineno, "function": f.name} for f in tb],
                }, 500)
            return JsonResponse({"message": "Server Error"}, 500)
        if debug:
            body = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            page = (
                "<!doctype html><html><head><meta charset='utf-8'><title>Error</title>"
                "<style>body{font-family:ui-monospace,monospace;background:#1b1b1f;color:#eee;padding:2rem}"
                "h1{color:#ff7a59}pre{background:#111;padding:1rem;overflow:auto;border-radius:6px}</style></head><body>"
                f"<h1>{html.escape(type(exc).__name__)}</h1><p>{html.escape(str(exc))}</p><pre>{html.escape(body)}</pre></body></html>"
            )
            return HTMLResponse(page, 500)
        return self._html_error(500, "Server Error", {})

    def _html_error(self, status: int, message: str, headers: dict[str, str]) -> Response:
        view_name = f"errors.{status}"
        try:
            views = self.app.make("view")
            if views.exists(view_name):
                return HTMLResponse(views.make(view_name, {"status": status, "message": message}).render(), status, headers)
        except Exception:
            pass
        page = (
            f"<!doctype html><html><head><meta charset='utf-8'><title>{status} | {html.escape(_phrase(status))}</title>"
            "<style>body{font-family:system-ui,sans-serif;display:flex;height:100vh;align-items:center;justify-content:center;margin:0;color:#636b6f}"
            ".c{text-align:center}.s{font-size:3rem;border-right:2px solid #ccc;padding-right:1rem;margin-right:1rem;display:inline-block}</style></head>"
            f"<body><div class='c'><span class='s'>{status}</span><span>{html.escape(message)}</span></div></body></html>"
        )
        return HTMLResponse(page, status, headers)

    def _fallback_500(self, exc: Exception) -> Response:
        return JsonResponse({"message": "Server Error"}, 500)
