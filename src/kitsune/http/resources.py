"""API resources: shape models for JSON (Laravel's ``JsonResource``)."""

from __future__ import annotations

from typing import Any

from kitsune.http.response import JsonResponse


class _Missing:
    pass


MISSING = _Missing()


class JsonResource:
    wrap: str | None = "data"

    def __init__(self, resource: Any) -> None:
        self.resource = resource
        self._additional: dict[str, Any] = {}
        self.status = 200

    def to_dict(self, request: Any) -> dict[str, Any]:
        return self.resource.to_dict() if hasattr(self.resource, "to_dict") else dict(self.resource)

    # conditional attributes -------------------------------------------------------------
    @staticmethod
    def when(condition: Any, value: Any, default: Any = MISSING) -> Any:
        if condition:
            return value() if callable(value) else value
        return default() if callable(default) else default

    @staticmethod
    def merge_when(condition: Any, values: dict[str, Any]) -> Any:
        return _Merge(values) if condition else MISSING

    def additional(self, data: dict[str, Any]) -> "JsonResource":
        self._additional.update(data)
        return self

    def response(self, status: int = 200) -> "JsonResource":
        self.status = status
        return self

    @classmethod
    def collection(cls, items: Any) -> "ResourceCollection":
        return ResourceCollection(cls, items)

    def resolve(self, request: Any) -> Any:
        return _clean(self.to_dict(request), request)

    def to_response(self, request: Any) -> JsonResponse:
        body: dict[str, Any] = {self.wrap: self.resolve(request)} if self.wrap else dict(self.resolve(request))
        body.update(self._additional)
        return JsonResponse(body, self.status)


class _Merge:
    def __init__(self, values: dict[str, Any]) -> None:
        self.values = values


def _clean(value: Any, request: Any) -> Any:
    if isinstance(value, JsonResource):
        return value.resolve(request)
    if isinstance(value, ResourceCollection):
        return value.resolve(request)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if isinstance(v, _Merge):
                out.update(_clean(v.values, request))
            elif v is not MISSING:
                out[k] = _clean(v, request)
        return out
    if isinstance(value, (list, tuple)):
        return [_clean(v, request) for v in value]
    return value


class ResourceCollection:
    wrap = "data"

    def __init__(self, resource_cls: type[JsonResource], items: Any) -> None:
        self.resource_cls = resource_cls
        self.items = items
        self._additional: dict[str, Any] = {}

    def additional(self, data: dict[str, Any]) -> "ResourceCollection":
        self._additional.update(data)
        return self

    def _seq(self) -> list[Any]:
        items = self.items["data"] if isinstance(self.items, dict) and "data" in self.items else self.items
        return list(items.all() if hasattr(items, "all") else items)

    def resolve(self, request: Any) -> list[Any]:
        return [self.resource_cls(i).resolve(request) for i in self._seq()]

    def to_response(self, request: Any) -> JsonResponse:
        body: dict[str, Any] = {"data": self.resolve(request)}
        if isinstance(self.items, dict) and "total" in self.items:  # a paginator result from Pyloquent
            body["meta"] = {k: v for k, v in self.items.items() if k != "data"}
        body.update(self._additional)
        return JsonResponse(body)
