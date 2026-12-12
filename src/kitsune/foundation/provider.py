from __future__ import annotations

from typing import Any


class ServiceProvider:
    """Register bindings in ``register()``; do work that needs other services in ``boot()``.

    ``startup()`` / ``shutdown()`` are async hooks run once at server start/stop (open and close
    database connections here).
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    def register(self) -> None:
        pass

    def boot(self) -> None:
        pass

    async def startup(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass
