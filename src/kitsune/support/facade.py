"""Facades: static-looking access to services in the container."""

from __future__ import annotations

from typing import Any, ClassVar


class FacadeMeta(type):
    def __getattr__(cls, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(cls.get_facade_root(), name)


class Facade(metaclass=FacadeMeta):
    """Subclass and set ``accessor`` to a container key; attribute access proxies to the bound service."""

    accessor: ClassVar[Any] = None
    _app: ClassVar[Any] = None
    _fakes: ClassVar[dict] = {}

    @classmethod
    def set_facade_application(cls, app: Any) -> None:
        Facade._app = app
        Facade._fakes = {}

    @classmethod
    def get_facade_application(cls) -> Any:
        return Facade._app

    @classmethod
    def get_facade_root(cls) -> Any:
        if cls.accessor in Facade._fakes:
            return Facade._fakes[cls.accessor]
        if Facade._app is None:
            raise RuntimeError("A facade root has not been set. Create an Application first.")
        return Facade._app.make(cls.accessor)

    @classmethod
    def swap(cls, instance: Any) -> None:
        Facade._fakes[cls.accessor] = instance

    @classmethod
    def clear_resolved_instance(cls) -> None:
        Facade._fakes.pop(cls.accessor, None)
