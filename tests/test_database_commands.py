"""Migration, seeding and table-migration commands, run in-process against a project on SQLite; other dialects with a recording fake."""
import contextlib
import io
import sys

import pytest

from kitsune.console.command import Output
from kitsune.console.commands.database import _quote, drop_all_tables, merged_migration_path
from kitsune.console.installer import create_project
from kitsune.foundation import Application


@contextlib.contextmanager
def project_modules(path):
    """Import the generated project's own `app`/`database` packages, not the test suite's fixture application of the same names."""
    names = ("app", "database", "bootstrap", "config", "routes")
    saved = {m: sys.modules.pop(m) for m in list(sys.modules) if m.split(".")[0] in names}
    sys.path.insert(0, str(path))
    try:
        yield
    finally:
        sys.path.remove(str(path))
        for m in [m for m in sys.modules if m.split(".")[0] in names]:
            del sys.modules[m]
        sys.modules.update(saved)


@pytest.fixture
def project(tmp_path):
    path = create_project("dbcmds", tmp_path)
    app = Application.configure(path).with_config({"session.driver": "array", "app.env": "testing"}).create()
    return app, path


async def shok(app, *argv):
    out = Output(io.StringIO(), colour=False)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


async def test_migration_lifecycle_commands(project):
    app, path = project
    code, text = await shok(app, "migrate:status")
    assert code == 0 and "No" in text and "create_users_table" in text
    code, text = await shok(app, "migrate")
    assert code == 0 and "DONE" in text
    assert "Nothing to migrate." in (await shok(app, "migrate"))[1]
    assert "Yes" in (await shok(app, "migrate:status"))[1]
    code, text = await shok(app, "migrate:rollback")
    assert code == 0 and "ROLLED BACK" in text
    assert (await shok(app, "migrate"))[0] == 0
    assert (await shok(app, "migrate:rollback", "--step=3"))[0] == 0
    assert "Nothing to rollback." in (await shok(app, "migrate:rollback"))[1]
    await shok(app, "migrate")
    code, text = await shok(app, "migrate:reset")
    assert code == 0 and "ROLLED BACK" in text and "Nothing to rollback." in (await shok(app, "migrate:reset"))[1]
    code, text = await shok(app, "migrate:refresh")
    assert code == 0 and "DONE" in text
    code, text = await shok(app, "migrate:fresh")
    assert code == 0 and "Dropped" in text and "DONE" in text
    empty = path / "database" / "migrations"
    for file in empty.glob("*.py"):
        file.unlink()
    assert "No migrations found." in (await shok(app, "migrate:status"))[1]


async def test_seed_commands_and_errors(project):
    app, path = project
    seeders = path / "database" / "seeders"
    (seeders / "extra_seeder.py").write_text("from kitsune.database import Seeder\n\n\nclass ExtraSeeder(Seeder):\n    async def run(self):\n        self.app.seen = getattr(self.app, 'seen', []) + ['extra']\n")
    (seeders / "database_seeder.py").write_text("from kitsune.database import Seeder\nfrom database.seeders.extra_seeder import ExtraSeeder\n\n\nclass DatabaseSeeder(Seeder):\n"
                                                "    async def run(self):\n        self.app.seen = getattr(self.app, 'seen', []) + ['main']\n        await self.call(ExtraSeeder, ExtraSeeder(self.app))\n")
    with project_modules(path):
        await shok(app, "migrate")
        code, text = await shok(app, "db:seed")
        assert code == 0, text
        assert "database.seeders.database_seeder.DatabaseSeeder" in text and app.seen == ["main", "extra", "extra"]
        assert (await shok(app, "db:seed", "--class=ExtraSeeder"))[0] == 0 and app.seen[-1] == "extra"
        assert (await shok(app, "db:seed", "--class=database.seeders.extra_seeder.ExtraSeeder"))[0] == 0
        code, text = await shok(app, "db:seed", "--class=Nonexistent")
        assert code == 1 and "Unable to load seeder" in text
        assert (await shok(app, "migrate", "--seed"))[0] == 0
        assert (await shok(app, "migrate:refresh", "--seed"))[0] == 0 and (await shok(app, "migrate:fresh", "--seed"))[0] == 0

    from kitsune.database import Seeder

    with pytest.raises(NotImplementedError):
        await Seeder().run()


async def test_package_migrations_are_merged_in_filename_order(project, tmp_path):
    app, path = project
    package = tmp_path / "pkg_migrations"
    package.mkdir()
    (package / "2000_01_01_000000_create_early_table.py").write_text(
        "from kitsune.database import Migration\n\n\nclass CreateEarlyTable(Migration):\n    async def up(self, schema):\n        await schema.create('early', lambda t: t.id())\n\n"
        "    async def down(self, schema):\n        await schema.drop_if_exists('early')\n")
    (package / "_ignored.py").write_text("raise RuntimeError('never copied')\n")
    assert merged_migration_path(app) == app.base_path("database/migrations")
    app.migration_paths.extend([str(package), str(tmp_path / "does-not-exist")])
    merged = merged_migration_path(app)
    assert merged.endswith("framework/migrations")
    import os

    names = sorted(os.listdir(merged))
    assert names[0] == "2000_01_01_000000_create_early_table.py" and "_ignored.py" not in names and any("create_users" in n for n in names)
    code, text = await shok(app, "migrate")
    assert code == 0 and text.index("create_early_table") < text.index("create_users_table")


async def test_every_table_migration_generator_makes_a_runnable_migration(project):
    app, path = project
    generators = {"queue:table": "jobs", "queue:failed-table": "failed_jobs", "cache:table": "cache", "session:table": "sessions",
                  "notifications:table": "notifications", "password-reset:table": "password_reset_tokens"}
    for command in generators:
        code, text = await shok(app, command)
        assert code == 0 and "created successfully" in text, (command, text)
        again = await shok(app, command)
        assert again[0] == 1 and "already exists" in again[1]
    code, text = await shok(app, "migrate")
    assert code == 0
    await app.ensure_started()
    tables = await app.make("schema").get_tables()
    assert all(t in tables for t in generators.values()), tables
    assert (await shok(app, "migrate:rollback", "--step=5"))[0] == 0
    remaining = await app.make("schema").get_tables()
    assert not any(t in remaining for t in generators.values())
    await app.shutdown()


async def test_migrate_diff_creates_alter_migrations_for_real_tables(project):
    app, path = project
    await shok(app, "migrate")
    code, text = await shok(app, "migrate:diff", "sync_users", "--model=User")
    assert code == 0 and "created successfully" in text
    code, text = await shok(app, "migrate:diff", "sync_users", "--model=User")
    assert code == 1 and "already exists" in text
    (path / "app/models/gizmo.py").write_text("from typing import Optional\nfrom kitsune.database import Model\n\n\nclass Gizmo(Model):\n    __table__ = 'gizmos'\n    id: Optional[int] = None\n    name: str\n")
    with project_modules(path):
        code, text = await shok(app, "migrate:diff", "add_gizmos", "--model=Gizmo")
        assert code == 1 and "does not exist yet" in text


async def test_cache_clear_and_queue_work_output(project):
    app, path = project
    cache = app.make("cache")
    await app.ensure_started()
    await cache.put("k", "v", 60)
    await app.shutdown()
    code, text = await shok(app, "cache:clear")
    assert code == 0 and "cleared" in text
    code, text = await shok(app, "queue:work", "--stop-when-empty", "--sleep=0.01")
    assert code == 1 and "runs jobs immediately" in text                                     # the default sync connection has nothing to work
    app.make("config").set("queue.default", "memory")
    code, text = await shok(app, "queue:work", "--stop-when-empty", "--sleep=0.01")
    assert code == 0 and "Processed 0 job(s)." in text and "Processing jobs" not in text
    code, text = await shok(app, "queue:work", "--max-time=1", "--max-jobs=0", "--once", "--tries=2")
    assert code == 0 and "Processed" in text


# ---- dropping tables on other dialects ----------------------------------------------------------------------------------------------------
class RecordingConnection:
    def __init__(self, grammar_name, log):
        self.grammar = type(grammar_name, (), {})()
        self.log = log

    async def execute(self, sql, *params):
        self.log.append(sql)


class FakeTransaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *exc):
        return False


class FakeDb:
    def __init__(self, grammar_name, log):
        self._connection = RecordingConnection(grammar_name, log)

    def connection(self):
        return self._connection

    def transaction(self):
        return FakeTransaction(self._connection)


class FakeSchema:
    async def get_tables(self):
        return ["sqlite_sequence", "users", 'we"ird', "posts"]


class FakeApp:
    def __init__(self, grammar_name, log):
        self.parts = {"db": FakeDb(grammar_name, log), "schema": FakeSchema()}

    def make(self, name):
        return self.parts[name]


async def test_dropping_all_tables_per_dialect():
    log = []
    assert await drop_all_tables(FakeApp("SQLiteGrammar", log)) == ["users", 'we"ird', "posts"]
    assert log == ["PRAGMA foreign_keys = OFF", 'DROP TABLE IF EXISTS "users"', 'DROP TABLE IF EXISTS "we""ird"', 'DROP TABLE IF EXISTS "posts"', "PRAGMA foreign_keys = ON"]
    log.clear()
    await drop_all_tables(FakeApp("MySQLGrammar", log))
    assert log == ["SET FOREIGN_KEY_CHECKS = 0", "DROP TABLE IF EXISTS `users`", 'DROP TABLE IF EXISTS `we"ird`', "DROP TABLE IF EXISTS `posts`", "SET FOREIGN_KEY_CHECKS = 1"]
    log.clear()
    await drop_all_tables(FakeApp("PostgreSQLGrammar", log))
    assert log == ['DROP TABLE IF EXISTS "users" CASCADE', 'DROP TABLE IF EXISTS "we""ird" CASCADE', 'DROP TABLE IF EXISTS "posts" CASCADE']
    assert _quote("a`b", mysql=True) == "`a``b`"


async def test_foreign_key_checks_are_restored_even_when_a_drop_fails():
    class Exploding(RecordingConnection):
        async def execute(self, sql, *params):
            await super().execute(sql, *params)
            if "DROP" in sql:
                raise RuntimeError("drop failed")

    log = []
    app = FakeApp("MySQLGrammar", log)
    app.parts["db"]._connection = Exploding("MySQLGrammar", log)
    with pytest.raises(RuntimeError):
        await drop_all_tables(app)
    assert log[-1] == "SET FOREIGN_KEY_CHECKS = 1"
    log.clear()
    app = FakeApp("SQLiteGrammar", log)
    app.parts["db"]._connection = Exploding("SQLiteGrammar", log)
    with pytest.raises(RuntimeError):
        await drop_all_tables(app)
    assert log[-1] == "PRAGMA foreign_keys = ON"
