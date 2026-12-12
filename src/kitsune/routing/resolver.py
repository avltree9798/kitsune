"""Turning a route's action into a call: argument injection, implicit model binding, response conversion."""

from __future__ import annotations

import inspect
import typing
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from pyloquent import Model as PyloquentModel
from pyloquent.exceptions import ModelNotFoundException
from pydantic import BaseModel
from starlette.requests import Request as StarletteRequest

from kitsune.container import BindingResolutionError, type_hints, unwrap_optional
from kitsune.database.coerce import NotCoercible, coerce_for_model
from kitsune.http.exceptions import NotFoundHttpException
from kitsune.http.websocket import WebSocket
from kitsune.http.response import BaseResponse, HTMLResponse, JsonResponse, Response

_SCALARS = (str, int, float, bool, bytes, list, dict, tuple, set)


@dataclass
class PreparedAction:
    fn: Callable[..., Any]
    controller: Any = None
    method_name: str = "__invoke"


class ActionInvoker:
    def __init__(self, app: Any) -> None:
        self.app = app

    def prepare(self, route: Any) -> PreparedAction:
        action = route.action
        if isinstance(action, (tuple, list)) and len(action) == 2:
            target, method = action
            controller = self.app.make(target) if inspect.isclass(target) else target
            if not hasattr(controller, method):
                raise BindingResolutionError(f"Method [{method}] does not exist on [{type(controller).__name__}].")
            return PreparedAction(getattr(controller, method), controller, method)
        if inspect.isclass(action):
            controller = self.app.make(action)
            if not callable(controller):
                raise BindingResolutionError(f"Controller [{action.__name__}] is not invokable.")
            return PreparedAction(controller.__call__, controller, "__invoke")
        if callable(action):
            return PreparedAction(action)
        raise BindingResolutionError(f"Invalid route action [{action!r}].")

    async def run(self, route: Any, prepared: PreparedAction, request: Any) -> Response:
        args = await self.resolve_arguments(prepared.fn, route, request)
        result = prepared.fn(**args)
        if inspect.isawaitable(result):
            result = await result
        return await to_response(request, result)

    async def bind_models(self, request: Any) -> None:
        """Resolve implicit model bindings once and cache them on the request (so ``can:`` middleware can use them)."""
        prepared = getattr(request, "_prepared", None)
        route = request.route()
        if prepared is None or route is None or getattr(request, "_models_bound", False):
            return
        hints = type_hints(prepared.fn)
        for name in inspect.signature(prepared.fn).parameters:
            ann = unwrap_optional(hints.get(name, inspect.Parameter.empty))
            if inspect.isclass(ann) and issubclass(ann, PyloquentModel) and name in request.route_params and name not in request._bound:
                request._bound[name] = await self._bind_model(ann, request.route_params[name], route.binding_fields.get(name))
        request._models_bound = True

    async def resolve_arguments(self, fn: Callable[..., Any], route: Any, request: Any) -> dict[str, Any]:
        from kitsune.validation.form_request import FormRequest

        params = request.route_params
        sig = inspect.signature(fn)
        hints = type_hints(fn)
        out: dict[str, Any] = {}
        for name, p in sig.parameters.items():
            if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
                continue
            ann = unwrap_optional(hints.get(name, p.annotation))
            if ann is typing.Any:                       # `x: Any` says nothing about the type: same as no annotation
                ann = inspect.Parameter.empty
            is_cls = inspect.isclass(ann)
            if is_cls and issubclass(ann, StarletteRequest):
                out[name] = request
            elif (is_cls and issubclass(ann, WebSocket)) or (name in ("ws", "websocket") and ann is inspect.Parameter.empty):
                out[name] = request.state.websocket
            elif is_cls and issubclass(ann, FormRequest):
                form = ann(request)
                await form.resolve()
                out[name] = form
            elif is_cls and issubclass(ann, PyloquentModel) and name in params:
                if name not in request._bound:
                    request._bound[name] = await self._bind_model(ann, params[name], route.binding_fields.get(name))
                out[name] = request._bound[name]
            elif name in params:
                out[name] = self._cast(params[name], ann)
            elif name == "request" and ann is inspect.Parameter.empty:
                out[name] = request
            elif is_cls and ann not in _SCALARS and ann is not inspect.Parameter.empty and (self.app.bound(ann) or not inspect.isabstract(ann)):
                try:
                    out[name] = self.app.make(ann)
                except BindingResolutionError:
                    if p.default is p.empty:
                        raise
            elif p.default is not p.empty:
                continue
            elif self.app.bound(name):
                out[name] = self.app.make(name)
            else:
                raise BindingResolutionError(f"Unable to resolve parameter [{name}] for route [{route.uri}].")
        return out

    @staticmethod
    def _cast(value: Any, ann: Any) -> Any:
        if ann in (inspect.Parameter.empty, str, Any) or not inspect.isclass(ann):
            return value
        try:
            if ann is bool:
                return str(value).lower() in {"1", "true", "yes", "on"}
            if ann is uuid.UUID:
                return uuid.UUID(str(value))
            if ann in (int, float):
                return ann(value)
        except (ValueError, TypeError):
            raise NotFoundHttpException()
        return value

    @staticmethod
    async def _bind_model(model: type, value: Any, field: str | None) -> Any:
        key = field or (model.get_route_key_name() if hasattr(model, "get_route_key_name") else getattr(model, "route_key_name", None) or model.__primary_key__)
        try:
            value = coerce_for_model(model, key, value)
        except NotCoercible:
            raise ModelNotFoundException(model, value)
        if hasattr(model, "resolve_route_binding"):
            found = await model.resolve_route_binding(value, field)
        else:
            found = await model.where(key, value).first()
        if found is None:
            raise ModelNotFoundException(model, value)
        return found


async def to_response(request: Any, result: Any) -> Response:
    """Convert whatever a controller returned into a Response."""
    if isinstance(result, BaseResponse):
        return result
    if hasattr(result, "to_response"):
        out = result.to_response(request)
        return await out if inspect.isawaitable(out) else out
    if isinstance(result, tuple) and result:
        body, *rest = result
        status = next((r for r in rest if isinstance(r, int)), 200)
        headers = next((r for r in rest if isinstance(r, dict)), None)
        resp = await to_response(request, body)
        resp.status_code = status if any(isinstance(r, int) for r in rest) else resp.status_code
        for k, v in (headers or {}).items():
            resp.headers[k] = v
        return resp
    if result is None:
        return Response(b"", 200)
    if isinstance(result, str):
        return HTMLResponse(result)
    if isinstance(result, (bytes, bytearray)):
        return Response(bytes(result))
    if isinstance(result, (dict, list, int, float, bool, PyloquentModel, BaseModel)) or hasattr(result, "to_list") or hasattr(result, "to_dict"):
        return JsonResponse(result)
    return JsonResponse(result)
