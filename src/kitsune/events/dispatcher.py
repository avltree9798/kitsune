"""Application event dispatcher (Laravel's ``Event``)."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from kitsune.support.str import Str
from kitsune.support.taps import Taps


class Dispatcher:
    def __init__(self, app: Any = None) -> None:
        self.app = app
        self._listeners: dict[Any, list[Any]] = {}
        self.taps = Taps()               # every dispatched event, for recording tools (called with the event and its payload)

    def listen(self, event: Any, listener: Any = None) -> Any:
        """``listen(UserRegistered, handler)`` or as a decorator: ``@events.listen(UserRegistered)``."""
        if listener is None:
            def deco(fn: Any) -> Any:
                self.listen(event, fn)
                return fn
            return deco
        for e in (event if isinstance(event, (list, tuple)) else [event]):
            self._listeners.setdefault(e, []).append(listener)
        return listener

    def subscribe(self, subscriber: Any) -> None:
        instance = self.app.make(subscriber) if inspect.isclass(subscriber) and self.app else (subscriber() if inspect.isclass(subscriber) else subscriber)
        instance.subscribe(self)

    def has_listeners(self, event: Any) -> bool:
        return bool(self._matching(event))

    def forget(self, event: Any) -> None:
        self._listeners.pop(event, None)

    def forget_listener(self, event: Any, listener: Any) -> None:
        """Remove one listener (``forget`` removes them all); unknown listeners are ignored."""
        listeners = self._listeners.get(event, [])
        if listener in listeners:
            listeners.remove(listener)

    def _matching(self, event: Any) -> list[Any]:
        found: list[Any] = []
        keys: list[Any] = []
        if isinstance(event, str):
            keys = [event]
            for k in self._listeners:
                if isinstance(k, str) and "*" in k and Str.is_(k, event):
                    keys.append(k)
        else:
            keys = [c for c in type(event).__mro__ if c is not object]
        for k in keys:
            found.extend(self._listeners.get(k, []))
        return found

    async def dispatch(self, event: Any, *payload: Any) -> list[Any]:
        """Call every listener. For class events the instance is passed; for string events ``*payload``."""
        results: list[Any] = []
        if self.taps:
            await self.taps.emit(event, payload)
        for listener in self._matching(event):
            args = payload if isinstance(event, str) else (event,)
            results.append(await self._call(listener, event, args))
        if not isinstance(event, str) and getattr(event, "should_broadcast", False) and self.app is not None and self.app.bound("broadcast"):
            await self.app.make("broadcast").broadcast_event(event)
        return results

    def registered_listener_paths(self) -> set[str]:
        return {f"{v.__module__}:{v.__qualname__}" for vs in self._listeners.values() for v in vs if inspect.isclass(v)}

    def registered_event_paths(self) -> set[str]:
        return {f"{k.__module__}:{k.__qualname__}" for k in self._listeners if inspect.isclass(k)}

    async def _call(self, listener: Any, event: Any, args: tuple[Any, ...]) -> Any:
        if inspect.isclass(listener) and getattr(listener, "should_queue", False) and self.app is not None:
            from kitsune.events.queued import CallQueuedListener
            from kitsune.queue.job import PendingDispatch

            pending = PendingDispatch(CallQueuedListener(listener, event, getattr(listener, "tries", 1), getattr(listener, "backoff", 0),
                                                         args if isinstance(event, str) else ()))
            for attr, method in (("queue", "on_queue"), ("connection", "on_connection"), ("delay", "delay")):
                if getattr(listener, attr, None) is not None:
                    getattr(pending, method)(getattr(listener, attr))
            return await pending
        if inspect.isclass(listener):
            listener = self.app.make(listener) if self.app else listener()
        fn = listener.handle if hasattr(listener, "handle") and not inspect.isroutine(listener) else listener
        out = fn(*args)
        return await out if inspect.isawaitable(out) else out


class EventFake(Dispatcher):
    """Swap in with ``Event.fake()``; records dispatches instead of calling listeners."""

    def __init__(self) -> None:
        super().__init__()
        self.dispatched: list[tuple[Any, tuple[Any, ...]]] = []

    async def dispatch(self, event: Any, *payload: Any) -> list[Any]:
        self.dispatched.append((event, payload))
        return []

    def _names(self, event: Any) -> list[Any]:
        return [e for e, _ in self.dispatched if (e == event if isinstance(event, str) else isinstance(e, event))]

    def assert_dispatched(self, event: Any, callback: Callable[[Any], bool] | None = None, times: int | None = None) -> None:
        matches = [e for e in self._names(event) if callback is None or callback(e)]
        assert matches, f"The expected [{getattr(event, '__name__', event)}] event was not dispatched."
        if times is not None:
            assert len(matches) == times, f"[{getattr(event, '__name__', event)}] was dispatched {len(matches)} times, expected {times}."

    def assert_not_dispatched(self, event: Any) -> None:
        assert not self._names(event), f"[{getattr(event, '__name__', event)}] was unexpectedly dispatched."

    def assert_nothing_dispatched(self) -> None:
        assert not self.dispatched, f"{len(self.dispatched)} events were dispatched unexpectedly."
