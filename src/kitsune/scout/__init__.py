"""Scout: full-text search for models.

``class Post(Searchable, Model)`` keeps an index in step with the table; ``await Post.search("kitsune").where("published", True).paginate(15)`` queries it.
Engines: ``database`` (LIKE across the searchable columns, fine for small tables), ``collection`` (filters in Python), ``meilisearch``, ``typesense`` and ``null``.
"""

from __future__ import annotations

import inspect
from typing import Any, Callable

from pyloquent.observers import ModelObserver

from kitsune.foundation.provider import ServiceProvider


async def _maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _app() -> Any:
    from kitsune.foundation.application import Application

    return Application.get_instance()


class SearchBuilder:
    """What ``Model.search(...)`` returns."""

    def __init__(self, model: type, query: str, callback: Callable[[Any, "SearchBuilder", str], Any] | None = None, soft_delete: bool = False) -> None:
        self.model, self.query = model, query
        self.callback = callback
        self.wheres: dict[str, Any] = {}
        self.where_ins: dict[str, list[Any]] = {}
        self.where_not_ins: dict[str, list[Any]] = {}
        self.orders: list[tuple[str, str]] = []
        self.limit: int | None = None
        self.index: str | None = None
        self.options: dict[str, Any] = {}

    def where(self, field: str, value: Any) -> "SearchBuilder":
        self.wheres[field] = value
        return self

    def where_in(self, field: str, values: list[Any]) -> "SearchBuilder":
        self.where_ins[field] = list(values)
        return self

    def where_not_in(self, field: str, values: list[Any]) -> "SearchBuilder":
        self.where_not_ins[field] = list(values)
        return self

    def order_by(self, field: str, direction: str = "asc") -> "SearchBuilder":
        self.orders.append((field, direction.lower()))
        return self

    def order_by_desc(self, field: str) -> "SearchBuilder":
        return self.order_by(field, "desc")

    def take(self, limit: int) -> "SearchBuilder":
        self.limit = limit
        return self

    def within(self, index: str) -> "SearchBuilder":
        self.index = index
        return self

    def with_(self, **options: Any) -> "SearchBuilder":
        self.options.update(options)
        return self

    def query_using(self, callback: Callable[[Any], Any]) -> "SearchBuilder":
        """Adjust the *database* query that loads the matched models (eager loads, scopes)."""
        self.callback = lambda query, builder, text: callback(query)
        return self

    def _engine(self) -> Any:
        return _app().make("scout").engine()

    async def raw(self) -> Any:
        return await self._engine().search(self)

    async def keys(self) -> list[Any]:
        return self._engine().map_ids(await self.raw())

    async def get(self) -> list[Any]:
        engine = self._engine()
        return await engine.map(self, await engine.search(self), self.model)

    async def first(self) -> Any:
        rows = await self.take(1).get()
        return rows[0] if rows else None

    async def paginate(self, per_page: int = 15, page: int = 1) -> dict[str, Any]:
        engine = self._engine()
        raw = await engine.paginate(self, per_page, page)
        models = await engine.map(self, raw, self.model)
        total = engine.get_total_count(raw)
        return {"data": models, "total": total, "per_page": per_page, "current_page": page, "last_page": max(1, -(-total // per_page))}


class Searchable:
    """Mixin for models. Override ``searchable_as`` / ``to_searchable_array`` / ``should_be_searchable`` to customise."""

    @classmethod
    def boot(cls) -> None:
        super().boot()  # type: ignore[misc]
        cls.observe(ScoutObserver())  # type: ignore[attr-defined]

    @classmethod
    def searchable_as(cls) -> str:
        prefix = _app().make("config").get("scout.prefix", "") or ""
        return f"{prefix}{cls.__table__ if getattr(cls, '__table__', None) else cls.__name__.lower() + 's'}"

    def to_searchable_array(self) -> dict[str, Any]:
        return {k: v for k, v in self.to_dict().items() if k != "password"}  # type: ignore[attr-defined]

    def should_be_searchable(self) -> bool:
        return True

    def scout_key(self) -> Any:
        return self.get_key()  # type: ignore[attr-defined]

    @classmethod
    def scout_key_name(cls) -> str:
        pk = cls.__primary_key__  # type: ignore[attr-defined]
        return pk if isinstance(pk, str) else pk[0]

    @classmethod
    def search(cls, query: str = "", callback: Callable[[Any, SearchBuilder, str], Any] | None = None) -> SearchBuilder:
        return SearchBuilder(cls, query, callback)

    async def searchable(self) -> None:
        await _app().make("scout").make_searchable([self])

    async def unsearchable(self) -> None:
        await _app().make("scout").remove_from_search([self])

    @classmethod
    async def make_all_searchable(cls, chunk: int | None = None) -> int:
        return await _app().make("scout").import_all(cls, chunk)

    @classmethod
    async def remove_all_from_search(cls) -> None:
        await _app().make("scout").engine().flush(cls)

    @classmethod
    async def without_syncing_to_search(cls, callback: Callable[[], Any]) -> Any:
        return await _app().make("scout").without_syncing(callback)


class ScoutObserver(ModelObserver):
    """Keeps the index in step: saved models are (re)indexed, deleted ones removed."""

    async def saved(self, model: Any) -> None:
        manager = _app().make("scout")
        if not manager.syncing:
            return
        if model.should_be_searchable():
            await manager.make_searchable([model])
        else:
            await manager.remove_from_search([model])

    async def deleted(self, model: Any) -> None:
        manager = _app().make("scout")
        if manager.syncing and not (manager.soft_delete and hasattr(model, "deleted_at")):
            await manager.remove_from_search([model])

    force_deleted = deleted

    async def restored(self, model: Any) -> None:
        await self.saved(model)


class ScoutManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.syncing = True
        self._engines: dict[str, Any] = {}
        self._custom: dict[str, Callable[[Any], Any]] = {}

    def setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"scout.{key}", default)

    @property
    def soft_delete(self) -> bool:
        return bool(self.setting("soft_delete", False))

    def extend(self, name: str, factory: Callable[[Any], Any]) -> None:
        self._custom[name] = factory

    def engine(self, name: str | None = None) -> Any:
        name = name or self.setting("driver", "database")
        if name not in self._engines:
            from kitsune.scout import engines

            if name in self._custom:
                self._engines[name] = self._custom[name](self.app)
            elif name in engines.BUILTIN:
                self._engines[name] = engines.BUILTIN[name](self.app)
            else:
                raise ValueError(f"Scout engine [{name}] is not supported.")
        return self._engines[name]

    async def without_syncing(self, callback: Callable[[], Any]) -> Any:
        previous, self.syncing = self.syncing, False
        try:
            return await _maybe(callback())
        finally:
            self.syncing = previous

    # -- indexing --------------------------------------------------------------------------------------------------------------------
    async def make_searchable(self, models: list[Any]) -> None:
        models = [m for m in models if m.should_be_searchable()]
        if not models:
            return
        if self.setting("queue", False):
            from kitsune.scout.jobs import MakeSearchable

            await MakeSearchable(models)
            return
        await self.engine().update(models)

    async def remove_from_search(self, models: list[Any]) -> None:
        if not models:
            return
        if self.setting("queue", False):
            from kitsune.scout.jobs import RemoveFromSearch

            await RemoveFromSearch(models)
            return
        await self.engine().delete(models)

    async def import_all(self, model: type, chunk: int | None = None) -> int:
        chunk = chunk or int(self.setting("chunk.searchable", 500))
        total, offset = 0, 0
        while True:
            rows = await model.query.order_by(model.scout_key_name()).offset(offset).limit(chunk).get()  # type: ignore[attr-defined]
            rows = list(rows)
            if not rows:
                return total
            await self.engine().update([r for r in rows if r.should_be_searchable()])
            total += len(rows)
            offset += chunk


def _commands() -> list[type]:
    from kitsune.console.command import Command
    from kitsune.support.helpers import import_string

    def resolve(name: str) -> type:
        return import_string(name if "." in name or ":" in name else f"app.models.{name.lower()}.{name}")

    class ScoutImport(Command):
        signature = "scout:import {model : The model class (Post or app.models.post.Post)} {--chunk= : Records per batch}"
        description = "Import the given model into the search index"

        async def handle(self) -> int:
            model = resolve(self.argument("model"))
            total = await self.app.make("scout").import_all(model, int(self.option("chunk")) if self.option("chunk") else None)
            self.info(f"Imported [{self.argument('model')}] {total} record(s).")
            return 0

    class ScoutFlush(Command):
        signature = "scout:flush {model : The model class}"
        description = "Flush all of the model's records from the index"

        async def handle(self) -> int:
            await self.app.make("scout").engine().flush(resolve(self.argument("model")))
            self.info(f"All [{self.argument('model')}] records have been flushed.")
            return 0

    class ScoutIndex(Command):
        signature = "scout:index {name : The index name} {--k|key= : The primary key}"
        description = "Create an index"

        async def handle(self) -> int:
            await self.app.make("scout").engine().create_index(self.argument("name"), {"primaryKey": self.option("key")} if self.option("key") else {})
            self.info(f'Index "{self.argument("name")}" created successfully.')
            return 0

    class ScoutDeleteIndex(Command):
        signature = "scout:delete-index {name : The index name}"
        description = "Delete an index"

        async def handle(self) -> int:
            await self.app.make("scout").engine().delete_index(self.argument("name"))
            self.info(f'Index "{self.argument("name")}" deleted.')
            return 0

    class ScoutSyncIndexSettings(Command):
        signature = "scout:sync-index-settings"
        description = "Sync your configured index settings with your search engine (Meilisearch)"

        async def handle(self) -> int:
            engine = self.app.make("scout").engine()
            if not hasattr(engine, "update_index_settings"):
                self.warn("The current engine does not support index settings.")
                return 0
            for model_name, settings in (self.app.make("config").get("scout.meilisearch.index_settings") or {}).items():
                model = resolve(model_name)
                await engine.update_index_settings(model.searchable_as(), settings)
                self.info(f"Settings for the [{model.searchable_as()}] index synced successfully.")
            return 0

    return [ScoutImport, ScoutFlush, ScoutIndex, ScoutDeleteIndex, ScoutSyncIndexSettings]


class ScoutServiceProvider(ServiceProvider):
    def register(self) -> None:
        config = self.app.make("config")
        for key, default in (("driver", "database"), ("prefix", ""), ("queue", False), ("soft_delete", False), ("chunk", {"searchable": 500, "unsearchable": 500})):
            if not config.has(f"scout.{key}"):
                config.set(f"scout.{key}", default)
        self.app.singleton("scout", lambda c: ScoutManager(c))
        self.app.alias("scout", ScoutManager)
        self.commands(_commands())
