"""Search engines: ``null``, ``collection``, ``database``, ``meilisearch``, ``typesense``."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx


def _json_or_empty(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _terms(text: str) -> list[str]:
    return [t for t in re.sub(r"[%_]", " ", text).split() if t]            # LIKE wildcards in user input are ignored, never interpreted


class Engine:
    async def update(self, models: list[Any]) -> None:
        raise NotImplementedError

    async def delete(self, models: list[Any]) -> None:
        raise NotImplementedError

    async def search(self, builder: Any) -> Any:
        raise NotImplementedError

    async def paginate(self, builder: Any, per_page: int, page: int) -> Any:
        raise NotImplementedError

    def map_ids(self, raw: Any) -> list[Any]:
        raise NotImplementedError

    async def map(self, builder: Any, raw: Any, model: type) -> list[Any]:
        raise NotImplementedError

    def get_total_count(self, raw: Any) -> int:
        raise NotImplementedError

    async def flush(self, model: type) -> None:
        raise NotImplementedError

    async def create_index(self, name: str, options: dict[str, Any]) -> None:
        raise NotImplementedError

    async def delete_index(self, name: str) -> None:
        raise NotImplementedError

    # -- shared: turn an ordered list of ids into models ---------------------------------------------------------------------------------------
    async def _models_for_ids(self, builder: Any, ids: list[Any], model: type) -> list[Any]:
        if not ids:
            return []
        from kitsune.database.coerce import NotCoercible, coerce_for_model

        key = model.scout_key_name()  # type: ignore[attr-defined]
        typed = []
        for i in ids:                                                       # engines hand ids back as strings; PostgreSQL will not compare them with an integer key
            try:
                typed.append(coerce_for_model(model, key, i))
            except NotCoercible:
                continue
        if not typed:
            return []
        query = model.query.where_in(key, typed)  # type: ignore[attr-defined]
        if builder.callback is not None:
            query = await _maybe(builder.callback(query, builder, builder.query)) or query
        by_key = {str(m.get_key()): m for m in await query.get()}
        return [by_key[str(i)] for i in ids if str(i) in by_key]


async def _maybe(value: Any) -> Any:
    return await value if asyncio.iscoroutine(value) else value        # not isawaitable(): a query builder is awaitable, and awaiting it would run it


class NullEngine(Engine):
    async def update(self, models: list[Any]) -> None:
        return None

    async def delete(self, models: list[Any]) -> None:
        return None

    async def search(self, builder: Any) -> list[Any]:
        return []

    async def paginate(self, builder: Any, per_page: int, page: int) -> list[Any]:
        return []

    def map_ids(self, raw: Any) -> list[Any]:
        return []

    async def map(self, builder: Any, raw: Any, model: type) -> list[Any]:
        return []

    def get_total_count(self, raw: Any) -> int:
        return 0

    async def flush(self, model: type) -> None:
        return None

    async def create_index(self, name: str, options: dict[str, Any]) -> None:
        return None

    async def delete_index(self, name: str) -> None:
        return None


class DatabaseEngine(NullEngine):
    """Searches the model's own table: every word must appear in at least one text column (``LIKE %word%``). Nothing to keep in sync."""

    def __init__(self, app: Any) -> None:
        self.app = app

    def _columns(self, model: type) -> list[str]:
        key = model.scout_key_name()  # type: ignore[attr-defined]
        hidden = set(getattr(model, "__hidden__", []) or [])
        return [name for name, field in model.model_fields.items() if name != key and name not in hidden and _is_text(field.annotation)]

    def _like(self) -> str:
        """PostgreSQL's LIKE is case-sensitive; SQLite and MySQL's are not. ILIKE makes the three agree."""
        grammar = self.app.make("db").connection().grammar
        return "ilike" if getattr(grammar, "supports_ilike", lambda: False)() else "like"

    def _query(self, builder: Any) -> Any:
        model = builder.model
        query = model.query
        for term in _terms(builder.query):
            columns = self._columns(model)
            if not columns:
                break
            query = query.where(lambda q, term=term: _any_like(q, columns, term, self._like()))
        for field, value in builder.wheres.items():
            query = query.where(field, value)
        for field, values in builder.where_ins.items():
            query = query.where_in(field, values)
        for field, values in builder.where_not_ins.items():
            query = query.where_not_in(field, values)
        for field, direction in builder.orders:
            query = query.order_by(field, direction)
        return query

    async def search(self, builder: Any) -> list[Any]:
        query = self._query(builder)
        if builder.limit is not None:
            query = query.limit(builder.limit)
        if builder.callback is not None:
            query = await _maybe(builder.callback(query, builder, builder.query)) or query
        return list(await query.get())

    async def paginate(self, builder: Any, per_page: int, page: int) -> dict[str, Any]:
        query = self._query(builder)
        total = await query.count()
        if builder.callback is not None:
            query = await _maybe(builder.callback(query, builder, builder.query)) or query
        return {"rows": list(await query.offset((page - 1) * per_page).limit(per_page).get()), "total": total}

    def map_ids(self, raw: Any) -> list[Any]:
        rows = raw["rows"] if isinstance(raw, dict) else raw
        return [r.get_key() for r in rows]

    async def map(self, builder: Any, raw: Any, model: type) -> list[Any]:
        return list(raw["rows"] if isinstance(raw, dict) else raw)

    def get_total_count(self, raw: Any) -> int:
        return raw["total"] if isinstance(raw, dict) else len(raw)


def _is_text(annotation: Any) -> bool:
    import typing

    if annotation is str:
        return True
    args = typing.get_args(annotation)
    return bool(args) and str in args


def _any_like(query: Any, columns: list[str], term: str, operator: str = "like") -> Any:
    pattern = f"%{term}%"
    query = query.where(columns[0], operator, pattern)
    for column in columns[1:]:
        query = query.or_where(column, operator, pattern)
    return query


class CollectionEngine(DatabaseEngine):
    """Loads the candidate rows and matches in Python (case-insensitive, every word in some searchable attribute): works on any database, slower on big tables."""

    def _matches(self, model_row: Any, terms: list[str]) -> bool:
        haystacks = [str(v).lower() for v in model_row.to_searchable_array().values() if v is not None]
        return all(any(t.lower() in h for h in haystacks) for t in terms)

    async def search(self, builder: Any) -> list[Any]:
        model = builder.model
        query = model.query
        for field, value in builder.wheres.items():
            query = query.where(field, value)
        for field, values in builder.where_ins.items():
            query = query.where_in(field, values)
        for field, values in builder.where_not_ins.items():
            query = query.where_not_in(field, values)
        for field, direction in builder.orders:
            query = query.order_by(field, direction)
        if builder.callback is not None:
            query = await _maybe(builder.callback(query, builder, builder.query)) or query
        terms = _terms(builder.query)
        rows = [r for r in await query.get() if r.should_be_searchable() and (not terms or self._matches(r, terms))]
        return rows[:builder.limit] if builder.limit is not None else rows

    async def paginate(self, builder: Any, per_page: int, page: int) -> dict[str, Any]:
        everything = await self.search(builder)
        return {"rows": everything[(page - 1) * per_page: page * per_page], "total": len(everything)}


# ---- Meilisearch -------------------------------------------------------------------------------------------------------------------------
class MeilisearchEngine(NullEngine):
    def __init__(self, app: Any, client: httpx.AsyncClient | None = None) -> None:
        cfg = app.make("config").get("scout.meilisearch", {}) or {}
        self.app, self._client = app, client
        self.host = str(cfg.get("host", "http://127.0.0.1:7700")).rstrip("/")
        self.key = cfg.get("key")
        self.wait = bool(cfg.get("wait", False))
        self.settings = cfg.get("index_settings", {}) or {}

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        if self._client is not None:
            response = await self._client.request(method, self.host + path, headers=headers, **kwargs)
        else:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.request(method, self.host + path, headers=headers, **kwargs)
        if response.status_code >= 400:
            body = _json_or_empty(response)
            raise SearchEngineError("Meilisearch", response.status_code, body.get("message") or response.text[:200], body.get("code"))
        body = response.json() if response.content else {}
        if self.wait and isinstance(body, dict) and "taskUid" in body and method != "GET":
            await self._wait(body["taskUid"])
        return body

    async def _wait(self, uid: int) -> None:
        for _ in range(200):
            task = await self._request("GET", f"/tasks/{uid}")
            if task.get("status") in ("succeeded", "failed", "canceled"):
                if task["status"] != "succeeded":
                    raise SearchEngineError("Meilisearch", 400, (task.get("error") or {}).get("message", task["status"]), (task.get("error") or {}).get("code"))
                return
            await asyncio.sleep(0.05)
        raise SearchEngineError("Meilisearch", 504, f"task {uid} did not finish in time")

    @staticmethod
    def _document(model: Any) -> dict[str, Any]:
        document = model.to_searchable_array()
        document[model.scout_key_name()] = model.scout_key()
        return json.loads(json.dumps(document, default=str))

    async def update(self, models: list[Any]) -> None:
        if not models:
            return
        model = type(models[0])
        index = model.searchable_as()
        await self._request("POST", f"/indexes/{index}/documents", params={"primaryKey": model.scout_key_name()}, json=[self._document(m) for m in models])
        settings = self.settings.get(f"{model.__module__}.{model.__name__}") or self.settings.get(model.__name__)
        if settings and index not in getattr(self, "_configured", set()):
            await self.update_index_settings(index, settings)
            self._configured = {*getattr(self, "_configured", set()), index}

    async def delete(self, models: list[Any]) -> None:
        if models:
            await self._request("POST", f"/indexes/{type(models[0]).searchable_as()}/documents/delete-batch", json=[m.scout_key() for m in models])

    @staticmethod
    def _filter(builder: Any) -> str | None:
        def literal(value: Any) -> str:
            return json.dumps(value) if isinstance(value, str) else ("true" if value is True else "false" if value is False else str(value))

        parts = [f"{f} = {literal(v)}" for f, v in builder.wheres.items()]
        parts += [f"{f} IN [{', '.join(literal(v) for v in vs)}]" for f, vs in builder.where_ins.items()]
        parts += [f"{f} NOT IN [{', '.join(literal(v) for v in vs)}]" for f, vs in builder.where_not_ins.items()]
        return " AND ".join(parts) or None

    async def _search(self, builder: Any, extra: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"q": builder.query, **extra, **builder.options}
        if (flt := self._filter(builder)):
            body["filter"] = flt
        if builder.orders:
            body["sort"] = [f"{f}:{d}" for f, d in builder.orders]
        try:
            return await self._request("POST", f"/indexes/{builder.index or builder.model.searchable_as()}/search", json=body)
        except SearchEngineError as exc:
            if exc.code == "index_not_found":                       # nothing has been indexed yet: no results, not an error
                return {"hits": [], "estimatedTotalHits": 0, "totalHits": 0}
            raise

    async def search(self, builder: Any) -> dict[str, Any]:
        return await self._search(builder, {"limit": builder.limit} if builder.limit is not None else {"limit": 1000})

    async def paginate(self, builder: Any, per_page: int, page: int) -> dict[str, Any]:
        return await self._search(builder, {"hitsPerPage": per_page, "page": page})

    def map_ids(self, raw: Any) -> list[Any]:
        return [hit["id"] if "id" in hit else next(iter(hit.values())) for hit in raw.get("hits", [])]

    def _ids(self, raw: Any, model: type) -> list[Any]:
        return [hit[model.scout_key_name()] for hit in raw.get("hits", [])]

    async def map(self, builder: Any, raw: Any, model: type) -> list[Any]:
        return await self._models_for_ids(builder, self._ids(raw, model), model)

    def get_total_count(self, raw: Any) -> int:
        return int(raw.get("totalHits", raw.get("estimatedTotalHits", len(raw.get("hits", [])))))

    async def flush(self, model: type) -> None:
        await self._request("DELETE", f"/indexes/{model.searchable_as()}/documents")  # type: ignore[attr-defined]

    async def create_index(self, name: str, options: dict[str, Any]) -> None:
        await self._request("POST", "/indexes", json={"uid": name, **options})

    async def delete_index(self, name: str) -> None:
        await self._request("DELETE", f"/indexes/{name}")

    async def update_index_settings(self, name: str, settings: dict[str, Any]) -> None:
        if settings.get("sortableAttributes") and "rankingRules" not in settings:
            # Meilisearch only uses `sort` as a tie-breaker unless it comes first: Scout's order_by() must be authoritative
            settings = {**settings, "rankingRules": ["sort", "words", "typo", "proximity", "attribute", "exactness"]}
        await self._request("PATCH", f"/indexes/{name}/settings", json=settings)


# ---- Typesense ---------------------------------------------------------------------------------------------------------------------------
class TypesenseEngine(NullEngine):
    def __init__(self, app: Any, client: httpx.AsyncClient | None = None) -> None:
        cfg = app.make("config").get("scout.typesense", {}) or {}
        node = cfg.get("client", {})
        self.app, self._client = app, client
        self.base = f"{node.get('protocol', 'http')}://{node.get('host', '127.0.0.1')}:{node.get('port', 8108)}"
        self.key = node.get("api_key", "")
        self.model_settings = cfg.get("model_settings", {}) or {}

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"X-TYPESENSE-API-KEY": self.key}
        if self._client is not None:
            response = await self._client.request(method, self.base + path, headers=headers, **kwargs)
        else:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.request(method, self.base + path, headers=headers, **kwargs)
        if response.status_code >= 400:
            raise SearchEngineError("Typesense", response.status_code, _json_or_empty(response).get("message", response.text[:200]))
        return response

    def _settings(self, model: type) -> dict[str, Any]:
        found = self.model_settings.get(f"{model.__module__}.{model.__name__}") or self.model_settings.get(model.__name__)
        if not found:
            raise SearchEngineError("Typesense", 400, f"No scout.typesense.model_settings entry for {model.__name__} (it needs a collection_schema and search_parameters.query_by).")
        return found

    @staticmethod
    def _document(model: Any) -> dict[str, Any]:
        document = json.loads(json.dumps(model.to_searchable_array(), default=str))
        document["id"] = str(model.scout_key())
        return document

    async def _ensure_collection(self, model: type) -> None:
        name = model.searchable_as()  # type: ignore[attr-defined]
        if (await self._request_status("GET", f"/collections/{name}")) == 404:
            await self._request("POST", "/collections", json={**self._settings(model)["collection_schema"], "name": name})

    async def _request_status(self, method: str, path: str) -> int:
        try:
            await self._request(method, path)
            return 200
        except SearchEngineError as exc:
            if exc.status == 404:
                return 404
            raise

    async def update(self, models: list[Any]) -> None:
        if not models:
            return
        model = type(models[0])
        await self._ensure_collection(model)
        lines = "\n".join(json.dumps(self._document(m)) for m in models)
        response = await self._request("POST", f"/collections/{model.searchable_as()}/documents/import", params={"action": "upsert"}, content=lines)
        failures = [json.loads(line) for line in response.text.splitlines() if line and not json.loads(line).get("success")]
        if failures:
            raise SearchEngineError("Typesense", 400, failures[0].get("error", "import failed"))

    async def delete(self, models: list[Any]) -> None:
        if models:
            ids = ",".join(str(m.scout_key()) for m in models)
            await self._request("DELETE", f"/collections/{type(models[0]).searchable_as()}/documents", params={"filter_by": f"id:[{ids}]"})

    @staticmethod
    def _filter(builder: Any) -> str | None:
        def literal(value: Any) -> str:
            return "true" if value is True else "false" if value is False else f"`{value}`" if isinstance(value, str) else str(value)

        parts = [f"{f}:={literal(v)}" for f, v in builder.wheres.items()]
        parts += [f"{f}:=[{','.join(literal(v) for v in vs)}]" for f, vs in builder.where_ins.items()]
        parts += [f"{f}:!=[{','.join(literal(v) for v in vs)}]" for f, vs in builder.where_not_ins.items()]
        return " && ".join(parts) or None

    async def _search(self, builder: Any, extra: dict[str, Any]) -> dict[str, Any]:
        model = builder.model
        params: dict[str, Any] = {"q": builder.query or "*", **self._settings(model).get("search_parameters", {}), **extra, **builder.options}
        if (flt := self._filter(builder)):
            params["filter_by"] = flt
        if builder.orders:
            params["sort_by"] = ",".join(f"{f}:{d}" for f, d in builder.orders)
        try:
            response = await self._request("GET", f"/collections/{builder.index or model.searchable_as()}/documents/search", params=params)
        except SearchEngineError as exc:
            if exc.status == 404:
                return {"hits": [], "found": 0}
            raise
        return response.json()

    async def search(self, builder: Any) -> dict[str, Any]:
        return await self._search(builder, {"per_page": builder.limit if builder.limit is not None else 250, "page": 1})

    async def paginate(self, builder: Any, per_page: int, page: int) -> dict[str, Any]:
        return await self._search(builder, {"per_page": per_page, "page": page})

    def map_ids(self, raw: Any) -> list[Any]:
        return [hit["document"]["id"] for hit in raw.get("hits", [])]

    async def map(self, builder: Any, raw: Any, model: type) -> list[Any]:
        return await self._models_for_ids(builder, self.map_ids(raw), model)

    def get_total_count(self, raw: Any) -> int:
        return int(raw.get("found", 0))

    async def flush(self, model: type) -> None:
        name = model.searchable_as()  # type: ignore[attr-defined]
        if await self._request_status("GET", f"/collections/{name}") != 404:
            await self._request("DELETE", f"/collections/{name}")           # drop and recreate: the schema comes from configuration
            await self._request("POST", "/collections", json={**self._settings(model)["collection_schema"], "name": name})

    async def create_index(self, name: str, options: dict[str, Any]) -> None:
        await self._request("POST", "/collections", json={"name": name, **options})

    async def delete_index(self, name: str) -> None:
        await self._request("DELETE", f"/collections/{name}")


class SearchEngineError(Exception):
    def __init__(self, engine: str, status: int, message: str, code: str | None = None) -> None:
        super().__init__(f"{engine}: {message}")
        self.engine, self.status, self.message, self.code = engine, status, message, code


BUILTIN = {"null": lambda app: NullEngine(), "database": DatabaseEngine, "collection": CollectionEngine, "meilisearch": MeilisearchEngine, "typesense": TypesenseEngine}
