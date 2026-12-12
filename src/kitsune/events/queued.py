"""Queued event listeners: a listener class with ``should_queue = True`` runs on a worker instead of inline."""

from __future__ import annotations

import inspect
from typing import Any

from kitsune.queue.job import Job, JobSerialisationError, _decode, _encode
from kitsune.support.helpers import import_string


def class_path(cls: type) -> str:
    if "<locals>" in cls.__qualname__:
        raise JobSerialisationError(f"{cls.__qualname__} is defined inside a function and cannot be queued.")
    return f"{cls.__module__}:{cls.__qualname__}"


class CallQueuedListener(Job):
    """Carries (listener class, event class, event data). Only listener/event classes that are *registered* with the
    dispatcher can be loaded, so a tampered queue row cannot name an arbitrary class."""

    def __init__(self, listener: type, event: Any, tries: int = 1, backoff: Any = 0, args: tuple[Any, ...] = ()) -> None:
        self.listener_path = class_path(listener)
        self.tries, self.backoff = tries, backoff
        self.args = _encode(list(args))
        if isinstance(event, str):
            self.event_name, self.event_path, self.event_data = event, None, None
        else:
            self.event_name, self.event_path = None, class_path(type(event))
            self.event_data = _encode({k: v for k, v in vars(event).items() if not k.startswith("_")})

    async def handle(self) -> None:
        from kitsune.foundation.application import Application

        dispatcher = Application.get_instance().make("events")
        listener_cls = import_string(self.listener_path)
        if self.listener_path not in dispatcher.registered_listener_paths() or not inspect.isclass(listener_cls):
            raise JobSerialisationError(f"[{self.listener_path}] is not a registered listener.")
        listener = Application.get_instance().make(listener_cls)
        if self.event_path is None:
            out = listener.handle(*(await _decode(self.args)))
            if inspect.isawaitable(out):
                await out
            return
        else:
            event: Any = None
            if self.event_path not in dispatcher.registered_event_paths():
                raise JobSerialisationError(f"[{self.event_path}] is not a registered event.")
            event_cls = import_string(self.event_path)
            event = event_cls.__new__(event_cls)
            for k, v in (await _decode(self.event_data)).items():
                setattr(event, k, v)
        out = listener.handle(event)
        if inspect.isawaitable(out):
            await out
