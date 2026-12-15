"""Migration and seeding commands (wrapping Pyloquent's MigrationRunner)."""

from __future__ import annotations

from typing import Any

from pyloquent.migrations import MigrationRunner

from kitsune.console.command import Command
from kitsune.support.helpers import import_string


def merged_migration_path(app: Any) -> str:
    """The application's migrations directory, or a merged copy of it and every package's when packages add some.

    One runner over one directory keeps ordering (by timestamped filename) and batch numbers correct across packages.
    """
    import shutil
    from pathlib import Path

    main = app.base_path(app.make("config").get("database.migrations", "database/migrations"))
    if not app.migration_paths:
        return main
    merged = Path(app.storage_path("framework", "migrations"))
    shutil.rmtree(merged, ignore_errors=True)
    merged.mkdir(parents=True, exist_ok=True)
    for source in [main, *app.migration_paths]:
        for file in sorted(Path(source).glob("*.py")) if Path(source).is_dir() else []:
            if not file.name.startswith("_"):
                shutil.copy2(file, merged / file.name)
    return str(merged)


def make_runner(app: Any, connection: str | None = None) -> MigrationRunner:
    db = app.make("db")
    path = merged_migration_path(app)
    return MigrationRunner(db.connection(connection), migrations_path=path, schema=app.make("schema"))


async def run_seeder(app: Any, cls_path: str | None = None, out: Any = None) -> str:
    target = cls_path or "database.seeders.database_seeder.DatabaseSeeder"
    if "." not in target:
        from kitsune.support.str import Str

        target = f"database.seeders.{Str.snake(target)}.{target}"
    seeder = import_string(target)
    await seeder(app).run()
    return target


def uses_hoshiko(app: Any, connection: str | None = None) -> bool:
    """Whether ``connection`` (default: the default connection) is a Hoshiko shared database."""
    cfg = app.make("config").get("database", {})
    name = connection or cfg.get("default", "sqlite")
    return (cfg.get("connections", {}).get(name) or {}).get("driver") == "hoshiko"


class HoshikoMigrations(Command):
    signature = "hoshiko:migrations {--output= : Output directory (default: database.hoshiko_migrations)}"
    description = "Compile the migrations into Hoshiko's SQL migration files"

    async def handle(self) -> int:
        from pathlib import Path

        from pyloquent.hoshiko import _compile

        config = self.app.make("config")
        output = self.app.base_path(self.option("output") or config.get("database.hoshiko_migrations", "database/hoshiko"))
        written = await _compile(Path(merged_migration_path(self.app)), Path(output))
        for path in written:
            self.line(f"  {path.name} " + self.out.styled("COMPILED", "32"))
        if not written:
            self.info("Nothing to compile: the Hoshiko migrations are up to date.")
        else:
            self.info("Hoshiko applies them when the deployment activates (`hoshiko dev` or `hoshiko deploy`).")
        return 0


class Migrate(Command):
    signature = "migrate {--seed : Run the database seeders after migrating} {--database= : The connection to use}"
    description = "Run the database migrations"

    async def handle(self) -> int:
        if uses_hoshiko(self.app, self.option("database")):
            self.error("This connection is a Hoshiko shared database: Hoshiko applies migrations when it activates a "
                       "deployment. Run `python shokunin hoshiko:migrations`, then `hoshiko dev` or `hoshiko deploy`.")
            return 1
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
