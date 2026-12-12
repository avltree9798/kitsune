"""Queued indexing (``scout.queue = True``): the jobs carry model keys, so they stay small and always index the latest row."""

from __future__ import annotations

from typing import Any

from kitsune.queue.job import Job, PendingDispatch


class _ModelJob(Job):
    def __init__(self, models: list[Any]) -> None:
        self.model_class = f"{type(models[0]).__module__}:{type(models[0]).__qualname__}"
        self.keys = [m.get_key() for m in models]
        self.snapshots = [m.to_searchable_array() for m in models] if self.uses_snapshots else []

    uses_snapshots = False

    def __await__(self) -> Any:
        from kitsune.foundation.application import Application

        return PendingDispatch(self).on_queue(Application.get_instance().make("config").get("scout.queue_name", None) or "default").__await__()

    def _model(self) -> Any:
        from kitsune.support.helpers import import_string

        return import_string(self.model_class)


class MakeSearchable(_ModelJob):
    async def handle(self) -> None:
        from kitsune.foundation.application import Application

        model = self._model()
        rows = await model.query.where_in(model.scout_key_name(), self.keys).get()
        await Application.get_instance().make("scout").engine().update([r for r in rows if r.should_be_searchable()])


class RemoveFromSearch(_ModelJob):
    uses_snapshots = True

    async def handle(self) -> None:
        from kitsune.foundation.application import Application

        model = self._model()
        stubs = []
        for key, snapshot in zip(self.keys, self.snapshots):
            stub = model.model_construct(**snapshot) if hasattr(model, "model_construct") else model(**snapshot)
            setattr(stub, model.scout_key_name(), key)
            stubs.append(stub)
        await Application.get_instance().make("scout").engine().delete(stubs)
