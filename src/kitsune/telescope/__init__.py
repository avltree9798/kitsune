"""Telescope: a debug assistant. Records requests, queries, exceptions, logs, jobs, mail, notifications, cache operations, events, model changes, scheduled tasks,
gate checks, commands, outgoing HTTP requests and rendered views into ``telescope_entries``, grouped in batches (one per request, command or job), and serves a dashboard.

Register ``kitsune.telescope.TelescopeServiceProvider``. It is meant for development and staging: the dashboard is open only in the ``local`` environment until
``Telescope.auth(...)`` says otherwise, and passwords, tokens and cookies are redacted before anything is stored.
"""

from __future__ import annotations

import contextvars
import datetime as _dt
import json
import uuid
from typing import Any, Callable


HIDDEN = "********"
_BATCH: contextvars.ContextVar["Batch | None"] = contextvars.ContextVar("telescope_batch", default=None)
_PAUSED: contextvars.ContextVar[bool] = contextvars.ContextVar("telescope_internal", default=False)


class IncomingEntry:
    def __init__(self, type_: str, content: dict[str, Any], tags: list[str] | None = None, family_hash: str | None = None, display_on_index: bool = True) -> None:
        self.uuid = str(uuid.uuid4())
        self.type, self.content, self.tags = type_, content, list(tags or [])
        self.family_hash, self.display_on_index = family_hash, display_on_index
        self.batch_id = ""
        self.created_at = _dt.datetime.now().replace(microsecond=0)

    def tag(self, *tags: str) -> "IncomingEntry":
        self.tags.extend(t for t in tags if t not in self.tags)
        return self


class Batch:
    def __init__(self, batch_id: str | None = None, owner: Any = None) -> None:
        self.id = batch_id or str(uuid.uuid4())
        self.owner = owner                                   # the taps are process-wide: only the Telescope that opened a batch may fill it
        self.entries: list[IncomingEntry] = []


def redact(data: Any, hidden: set[str]) -> Any:
    """Replace the values of sensitive keys, at any depth."""
    if isinstance(data, dict):
        return {k: (HIDDEN if str(k).lower() in hidden else redact(v, hidden)) for k, v in data.items()}
    if isinstance(data, list):
        return [redact(v, hidden) for v in data]
    return data


def trim(value: Any, limit: int = 4000) -> Any:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + f"... [{len(text) - limit} more characters]"


class Telescope:
    """``app.make("telescope")``: configuration, recording and the filter/tag callbacks."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._filter: Callable[[IncomingEntry], bool] | None = None
        self._tag: Callable[[IncomingEntry], list[str]] | None = None
        self._auth: Callable[..., Any] | None = None
        self.hidden_parameters = {"password", "password_confirmation", "_token", "token", "secret", "api_key", "authorization"}
        self.hidden_headers = {"authorization", "cookie", "x-csrf-token", "x-xsrf-token", "proxy-authorization"}
        self.recording = True
        self.watchers: list[Any] = []

    def setting(self, key: str, default: Any = None) -> Any:
        return self.app.make("config").get(f"telescope.{key}", default)

    # -- customisation ----------------------------------------------------------------------------------------------------------------
    def filter(self, callback: Callable[[IncomingEntry], bool]) -> None:
        """Keep only entries for which ``callback(entry)`` is true (e.g. ``lambda e: e.is_reportable_exception or env == "local"``)."""
        self._filter = callback

    def tag(self, callback: Callable[[IncomingEntry], list[str]]) -> None:
        self._tag = callback

    def hide_request_parameters(self, names: list[str]) -> None:
        self.hidden_parameters |= {n.lower() for n in names}

    def hide_request_headers(self, names: list[str]) -> None:
        self.hidden_headers |= {n.lower() for n in names}

    def auth(self, callback: Callable[..., Any]) -> None:
        self._auth = callback

    async def authorised(self, user: Any) -> bool:
        import inspect

        if self._auth is None:
            return self.app.environment("local") is True
        result = self._auth(user)
        return bool(await result if inspect.isawaitable(result) else result)

    # -- recording --------------------------------------------------------------------------------------------------------------------
    def enabled(self) -> bool:
        return bool(self.setting("enabled", True)) and self.recording and not _PAUSED.get()

    async def paused(self) -> bool:
        return await self.app.make("cache").store().get("telescope:paused") is not None

    def record(self, type_: str, content: dict[str, Any], tags: list[str] | None = None, family_hash: str | None = None, display_on_index: bool = True) -> IncomingEntry | None:
        """Buffer an entry in the current batch (requests, commands, jobs and scheduled tasks open one); outside a batch it is dropped."""
        batch = _BATCH.get()
        if batch is None or batch.owner is not self or not self.enabled():
            return None
        entry = IncomingEntry(type_, content, tags, family_hash, display_on_index)
        entry.batch_id = batch.id
        if self._tag is not None:
            entry.tag(*self._tag(entry))
        if self._filter is not None and not self._filter(entry):
            return None
        batch.entries.append(entry)
        return entry

    def begin(self, batch_id: str | None = None) -> contextvars.Token:
        return _BATCH.set(Batch(batch_id, self))

    async def finish(self, token: contextvars.Token | None = None) -> None:
        """Close the current batch and write its entries (without recording the writes themselves)."""
        batch = _BATCH.get()
        if token is not None:
            _BATCH.reset(token)
        else:
            _BATCH.set(None)
        if batch is None or not batch.entries:
            return
        flag = _PAUSED.set(True)
        try:
            await self.storage().store(batch.entries)
        except Exception:                                     # a debugging aid must never take the application down
            pass
        finally:
            _PAUSED.reset(flag)

    def storage(self) -> "DatabaseStorage":
        return DatabaseStorage(self.app)


class DatabaseStorage:
    def __init__(self, app: Any) -> None:
        self.app = app

    def _table(self, name: str = "telescope_entries") -> Any:
        return self.app.make("db").table(name, self.app.make("config").get("telescope.connection"))

    async def store(self, entries: list[IncomingEntry]) -> None:
        for entry in entries:
            await self._table().insert({"uuid": entry.uuid, "batch_id": entry.batch_id, "family_hash": entry.family_hash, "should_display_on_index": entry.display_on_index,
                                        "type": entry.type, "content": json.dumps(entry.content, default=str), "created_at": entry.created_at})
            for tag in dict.fromkeys(entry.tags):
                await self._table("telescope_entries_tags").insert({"entry_uuid": entry.uuid, "tag": tag})

    @staticmethod
    def _row(row: dict[str, Any], tags: list[str] | None = None) -> dict[str, Any]:
        return {"sequence": row["sequence"], "uuid": row["uuid"], "batch_id": row["batch_id"], "family_hash": row["family_hash"], "type": row["type"],
                "content": json.loads(row["content"]), "created_at": str(row["created_at"]), "tags": tags or []}

    async def find(self, entry_uuid: str) -> dict[str, Any] | None:
        row = await self._table().where("uuid", entry_uuid).first()
        if row is None:
            return None
        tags = [t["tag"] for t in await self._table("telescope_entries_tags").where("entry_uuid", entry_uuid).get()]
        return self._row(row, tags)

    async def get(self, type_: str | None = None, tag: str | None = None, before: int | None = None, take: int = 50, batch_id: str | None = None, family_hash: str | None = None) -> list[dict[str, Any]]:
        query = self._table().order_by("sequence", "desc")
        if type_:
            query = query.where("type", type_)
        if batch_id:
            query = query.where("batch_id", batch_id)
        else:
            query = query.where("should_display_on_index", True)
        if family_hash:
            query = query.where("family_hash", family_hash)
        if before:
            query = query.where("sequence", "<", before)
        if tag:
            ids = [t["entry_uuid"] for t in await self._table("telescope_entries_tags").where("tag", tag).get()]
            if not ids:
                return []
            query = query.where_in("uuid", ids)
        rows = await query.limit(take).get()
        tags: dict[str, list[str]] = {}
        if rows:
            for t in await self._table("telescope_entries_tags").where_in("entry_uuid", [r["uuid"] for r in rows]).get():
                tags.setdefault(t["entry_uuid"], []).append(t["tag"])
        return [self._row(r, tags.get(r["uuid"])) for r in rows]

    async def prune(self, before: _dt.datetime) -> int:
        old = [r["uuid"] for r in await self._table().where("created_at", "<", before).get()]
        for i in range(0, len(old), 500):
            await self._table("telescope_entries_tags").where_in("entry_uuid", old[i:i + 500]).delete()
        return await self._table().where("created_at", "<", before).delete() if old else 0

    async def clear(self) -> None:
        await self._table("telescope_entries_tags").where("tag", "!=", "").delete()
        await self._table().where("sequence", ">", 0).delete()

    async def monitoring(self) -> list[str]:
        return [r["tag"] for r in await self._table("telescope_monitoring").get()]

    async def monitor(self, tags: list[str]) -> None:
        known = set(await self.monitoring())
        for tag in tags:
            if tag not in known:
                known.add(tag)
                await self._table("telescope_monitoring").insert({"tag": tag})

    async def stop_monitoring(self, tag: str) -> None:
        await self._table("telescope_monitoring").where("tag", tag).delete()


from kitsune.telescope.provider import TelescopeServiceProvider  # noqa: E402
from kitsune.telescope.watchers import ALL_WATCHERS  # noqa: E402

__all__ = ["ALL_WATCHERS", "Batch", "DatabaseStorage", "IncomingEntry", "Telescope", "TelescopeServiceProvider", "redact", "trim"]
