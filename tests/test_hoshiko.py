"""Running on Hoshiko: the `--hoshiko` scaffold, compiled migrations, the migrate guard and storage mapping."""
import asyncio
import importlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from kitsune.console.command import Output
from kitsune.console.installer import create_project, main
from kitsune.foundation import Application

# The scaffold compiles migrations with Pyloquent's Hoshiko support, which is newer than the pinned Pyloquent release.
needs_pyloquent_hoshiko = pytest.mark.skipif(
    importlib.util.find_spec("pyloquent.hoshiko") is None, reason="this Pyloquent has no Hoshiko support"
)


@pytest.fixture
def compiler(monkeypatch):
    """Pyloquent's Hoshiko compiler, or a stand-in when the installed Pyloquent predates it.

    The stand-in writes one SQL file per migration the first time and nothing after that, which is all the
    installer and the command rely on; the real compiler is exercised end to end by Hoshiko's own CI.
    """
    if importlib.util.find_spec("pyloquent.hoshiko") is not None:
        return sys.modules.get("pyloquent.hoshiko") or importlib.import_module("pyloquent.hoshiko")

    async def _compile(source, output):
        output.mkdir(parents=True, exist_ok=True)
        written = []
        for number, migration in enumerate(sorted(Path(source).glob("*.py")), 1):
            path = output / f"{number:04d}_{migration.stem}.sql"
            if not path.exists():
                path.write_text(f"-- {migration.name}\n")
                written.append(path)
        return written

    fake = types.ModuleType("pyloquent.hoshiko")
    fake.__spec__ = importlib.machinery.ModuleSpec("pyloquent.hoshiko", None)
    fake._compile = _compile
    fake.compile_migrations = lambda source, output: asyncio.run(_compile(Path(source), Path(output)))
    monkeypatch.setitem(sys.modules, "pyloquent.hoshiko", fake)
    return fake


async def shok(app, *argv):
    out = Output(io.StringIO(), colour=False)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return create_project("shop", tmp_path_factory.mktemp("proj"), hoshiko=True)


def run(project, *args):
    env = {**os.environ}
    env.pop("APP_ENV", None)
    return subprocess.run([sys.executable, "shokunin", *args], cwd=project, capture_output=True, text=True, env=env,
                          timeout=120)


@needs_pyloquent_hoshiko
def test_scaffold_writes_a_hoshiko_project(project):
    lines = [line.strip() for line in (project / "worker.toml").read_text().splitlines()
             if line.strip() and not line.startswith("#")]  # no tomllib on Python 3.10
    for expected in ('name = "shop"', 'entrypoint = "bootstrap.app:app"', 'interface = "asgi"', "[databases.DB]",
                     'database_id = "shop-db"', 'migrations = "database/hoshiko"'):
        assert expected in lines, expected
    assert (project / "requirements.lock").exists()
    assert "DB_CONNECTION=hoshiko" in (project / ".env").read_text()
    compiled = sorted(p.name for p in (project / "database" / "hoshiko").glob("*.sql"))
    assert compiled and compiled[0].startswith("0001_") and "create_users_table" in compiled[0]
    assert 'CREATE TABLE "users"' in (project / "database" / "hoshiko" / compiled[0]).read_text()


@needs_pyloquent_hoshiko
def test_hoshiko_migrations_command_is_stable_and_migrate_points_at_it(project):
    before = {p.name: p.read_text() for p in (project / "database" / "hoshiko").glob("*.sql")}
    out = run(project, "hoshiko:migrations")
    assert out.returncode == 0, out.stdout + out.stderr
    assert {p.name: p.read_text() for p in (project / "database" / "hoshiko").glob("*.sql")} == before
    out = run(project, "migrate")
    assert out.returncode != 0
    assert "hoshiko:migrations" in out.stdout + out.stderr


def test_cli_flag(tmp_path, monkeypatch, compiler):
    monkeypatch.chdir(tmp_path)
    assert main(["new", "flagged", "--hoshiko"]) == 0
    assert (tmp_path / "flagged" / "worker.toml").exists()


def test_storage_follows_hoshiko_storage_dir(tmp_path, monkeypatch):
    app = Application(tmp_path / "app")
    assert app.storage_path("logs") == str(tmp_path / "app" / "storage" / "logs")
    monkeypatch.setenv("HOSHIKO_STORAGE_DIR", str(tmp_path / "persistent"))
    assert app.storage_path("logs", "kitsune.log") == str(tmp_path / "persistent" / "logs" / "kitsune.log")
    assert app.resolve_path("storage/framework/cache") == str(tmp_path / "persistent" / "framework" / "cache")
    assert app.resolve_path("database/database.sqlite") == str(Path(tmp_path / "app" / "database" / "database.sqlite"))


def test_hoshiko_scaffold_requires_pyloquent_support(tmp_path, monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "pyloquent.hoshiko" else real(name, *a))
    with pytest.raises(ValueError, match="Hoshiko support"):
        create_project("old", tmp_path, hoshiko=True)
    assert not (tmp_path / "old").exists()


def test_scaffold_and_commands_in_process(tmp_path, compiler):
    path = create_project("store", tmp_path, hoshiko=True)
    assert 'database_id = "store-db"' in (path / "worker.toml").read_text()
    assert "DB_CONNECTION=hoshiko" in (path / ".env").read_text()
    assert any((path / "database" / "hoshiko").glob("0001_*.sql"))

    # The commands, on an app whose default connection is SQLite (no Hoshiko process here).
    app = Application.configure(path).with_config({
        "session.driver": "array", "app.env": "testing", "database.default": "sqlite",
    }).create()

    async def go():
        code, text = await shok(app, "migrate", "--database=hoshiko")
        assert code == 1 and "hoshiko:migrations" in text
        code, text = await shok(app, "hoshiko:migrations")
        assert code == 0 and "up to date" in text
        (path / "database" / "migrations" / "2030_01_01_000000_create_notes_table.py").write_text(
            (path / "database" / "migrations" / "2024_01_01_000000_create_users_table.py").read_text()
            .replace('"users"', '"notes"')
        )
        code, text = await shok(app, "hoshiko:migrations", "--output=database/hoshiko")
        assert code == 0 and "COMPILED" in text and "create_notes_table" in text

    asyncio.run(go())
