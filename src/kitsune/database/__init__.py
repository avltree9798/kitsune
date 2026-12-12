"""Database layer: Pyloquent wired into the container."""

from __future__ import annotations

from pyloquent import Collection, Factory, Migration, SchemaBuilder, SoftDeletes
from pyloquent.database import set_manager

from kitsune.database.manager import DatabaseManager
from kitsune.database.model import Model
from kitsune.database.seeder import Seeder
from kitsune.foundation.provider import ServiceProvider


class DatabaseServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("db", lambda c: DatabaseManager(c))
        self.app.alias("db", DatabaseManager)
        self.app.singleton("schema", lambda c: SchemaBuilder(c.make("db").manager))

    def boot(self) -> None:
        set_manager(self.app.make("db").manager)

    async def startup(self) -> None:
        set_manager(self.app.make("db").manager)
        await self.app.make("db").connect()

    async def shutdown(self) -> None:
        await self.app.make("db").disconnect()


__all__ = [
    "Collection", "DatabaseManager", "DatabaseServiceProvider", "Factory", "Migration",
    "Model", "SchemaBuilder", "Seeder", "SoftDeletes",
]
