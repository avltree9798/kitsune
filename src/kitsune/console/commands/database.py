"""Migration and seeding commands (wrapping Pyloquent's MigrationRunner)."""

from __future__ import annotations

from typing import Any

from pyloquent.migrations import MigrationRunner

from kitsune.console.command import Command
from kitsune.support.helpers import import_string


def make_runner(app: Any, connection: str | None = None) -> MigrationRunner:
    db = app.make("db")
    path = app.base_path(app.make("config").get("database.migrations", "database/migrations"))
    return MigrationRunner(db.connection(connection), migrations_path=path, schema=app.make("schema"))


async def run_seeder(app: Any, cls_path: str | None = None, out: Any = None) -> str:
    target = cls_path or "database.seeders.database_seeder.DatabaseSeeder"
    if "." not in target:
        from kitsune.support.str import Str

        target = f"database.seeders.{Str.snake(target)}.{target}"
    seeder = import_string(target)
    await seeder(app).run()
    return target


class Migrate(Command):
    signature = "migrate {--seed : Run the database seeders after migrating} {--database= : The connection to use}"
    description = "Run the database migrations"

    async def handle(self) -> int:
        ran = await make_runner(self.app, self.option("database")).run()
        if not ran:
            self.info("Nothing to migrate.")
        for name in ran:
            self.line(f"  {name} " + self.out.styled("DONE", "32"))
        if self.option("seed"):
            await self.call("db:seed")
        return 0


class MigrateStatus(Command):
    signature = "migrate:status {--database= : The connection to use}"
    description = "Show the status of each migration"

    async def handle(self) -> int:
        status = await make_runner(self.app, self.option("database")).status()
        if not status["migrations"]:
            self.warn("No migrations found.")
            return 0
        self.table(["Ran?", "Migration"], [["Yes" if m["ran"] else "No", m["name"]] for m in status["migrations"]])
        return 0


class MigrateRollback(Command):
    signature = "migrate:rollback {--step=1 : The number of batches to roll back}"
    description = "Rollback the last database migration"

    async def handle(self) -> int:
        rolled = await make_runner(self.app).rollback(steps=int(self.option("step") or 1))
        if not rolled:
            self.info("Nothing to rollback.")
        for name in rolled:
            self.line(f"  {name} " + self.out.styled("ROLLED BACK", "33"))
        return 0


class MigrateReset(Command):
    signature = "migrate:reset"
    description = "Rollback all database migrations"

    async def handle(self) -> int:
        rolled = await make_runner(self.app).reset()
        for name in rolled:
            self.line(f"  {name} " + self.out.styled("ROLLED BACK", "33"))
        if not rolled:
            self.info("Nothing to rollback.")
        return 0


def _quote(identifier: str, mysql: bool = False) -> str:
    q = "`" if mysql else '"'
    return q + identifier.replace(q, q + q) + q


async def drop_all_tables(app: Any) -> list[str]:
    """Drop every table on the default connection, whatever the dialect and however they reference each other."""
    db = app.make("db")
    schema = app.make("schema")
    conn = db.connection()
    tables = [t for t in await schema.get_tables() if not t.startswith("sqlite_")]
    dialect = conn.grammar.__class__.__name__
    if dialect == "SQLiteGrammar":
        await conn.execute("PRAGMA foreign_keys = OFF")
        try:
            for t in tables:
                await conn.execute(f"DROP TABLE IF EXISTS {_quote(t)}")
        finally:
            await conn.execute("PRAGMA foreign_keys = ON")
    elif dialect == "MySQLGrammar":
        # FOREIGN_KEY_CHECKS is per connection: pin one connection for the whole sequence.
        async with db.transaction() as pinned:
            await pinned.execute("SET FOREIGN_KEY_CHECKS = 0")
            try:
                for t in tables:
                    await pinned.execute(f"DROP TABLE IF EXISTS {_quote(t, mysql=True)}")
            finally:
                await pinned.execute("SET FOREIGN_KEY_CHECKS = 1")
    else:  # PostgreSQL: CASCADE removes dependent foreign keys
        for t in tables:
            await conn.execute(f"DROP TABLE IF EXISTS {_quote(t)} CASCADE")
    return tables


class MigrateFresh(Command):
    signature = "migrate:fresh {--seed : Run the seeders afterwards}"
    description = "Drop all tables and re-run all migrations"

    async def handle(self) -> int:
        dropped = await drop_all_tables(self.app)
        self.line(f"Dropped {len(dropped)} table(s).")
        for name in await make_runner(self.app).run():
            self.line(f"  {name} " + self.out.styled("DONE", "32"))
        if self.option("seed"):
            await self.call("db:seed")
        return 0


class MigrateRefresh(Command):
    signature = "migrate:refresh {--seed : Run the seeders afterwards}"
    description = "Reset and re-run all migrations"

    async def handle(self) -> int:
        runner = make_runner(self.app)
        await runner.reset()
        for name in await runner.run():
            self.line(f"  {name} " + self.out.styled("DONE", "32"))
        if self.option("seed"):
            await self.call("db:seed")
        return 0


class DbSeed(Command):
    signature = "db:seed {--class= : The seeder class (default DatabaseSeeder)}"
    description = "Seed the database with records"

    async def handle(self) -> int:
        try:
            target = await run_seeder(self.app, self.option("class"))
        except (ImportError, AttributeError) as exc:
            self.error(f"Unable to load seeder: {exc}")
            return 1
        self.info(f"Database seeding completed ({target}).")
        return 0
