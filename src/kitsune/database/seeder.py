from __future__ import annotations

import inspect
from typing import Any


class Seeder:
    """``database/seeders/*.py``: implement ``run()``; call other seeders with ``await self.call(Other)``."""

    def __init__(self, app: Any = None) -> None:
        self.app = app

    async def run(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    async def call(self, *seeders: Any) -> None:
        for seeder in seeders:
            instance = seeder(self.app) if inspect.isclass(seeder) else seeder
            await instance.run()
