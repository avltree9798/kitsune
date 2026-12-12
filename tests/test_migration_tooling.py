"""make:migration --model and migrate:diff, run for real on SQLite, MySQL and PostgreSQL."""
import os
import subprocess
import sys
import textwrap

import pytest

from kitsune.console.installer import create_project

DATABASES = {
    "sqlite": {},
    "mysql": {"DB_CONNECTION": "mysql", "DB_HOST": "127.0.0.1", "DB_PORT": "33306", "DB_DATABASE": "kitsune_test", "DB_USERNAME": "root", "DB_PASSWORD": "secret"},
    "pgsql": {"DB_CONNECTION": "pgsql", "DB_HOST": "127.0.0.1", "DB_PORT": "55432", "DB_DATABASE": "kitsune_test", "DB_USERNAME": "postgres", "DB_PASSWORD": "secret"},
}
MODEL_V1 = textwrap.dedent('''
    from __future__ import annotations
    from datetime import datetime
    from typing import Optional
    from kitsune.database import Model

    class Widget(Model):
        __table__ = "widgets"
        id: Optional[int] = None
        name: str
        price: float = 0.0
        created_at: Optional[datetime] = None
        updated_at: Optional[datetime] = None
''')
MODEL_V2 = MODEL_V1.replace("price: float = 0.0\n", "price: float = 0.0\n    colour: Optional[str] = None\n")


def only_enabled(name):
    if name == "sqlite":
        return
    if os.environ.get("KITSUNE_TEST_SERVICES", "1") == "0":
        pytest.skip("service databases disabled")


@pytest.fixture(params=list(DATABASES))
def project(request, tmp_path):
    only_enabled(request.param)
    proj = create_project("tooling", tmp_path)
    env = {**os.environ, **DATABASES[request.param]}
    for k in ("APP_ENV",):
        env.pop(k, None)

    def run(*args):
        return subprocess.run([sys.executable, "shokunin", *args], cwd=proj, capture_output=True, text=True, env=env, timeout=120)

    run("migrate:fresh")      # clean slate on shared servers
    yield proj, run
    run("migrate:reset")
    run("migrate:fresh")


def migration_files(proj):
    return sorted((proj / "database" / "migrations").glob("*.py"))


def test_make_migration_from_a_model_then_diff_when_the_model_changes(project):
    proj, run = project
    (proj / "app/models/widget.py").write_text(MODEL_V1)

    made = run("make:migration", "create_widgets_table", "--model=Widget")
    assert made.returncode == 0, made.stdout + made.stderr
    created = next(p for p in migration_files(proj) if p.name.endswith("_create_widgets_table.py"))
    text = created.read_text()
    assert 'schema.create("widgets"' in text and 'table.string("name")' in text and "timestamps" in text
    assert run("migrate").returncode == 0

    (proj / "app/models/widget.py").write_text(MODEL_V2)
    diff = run("migrate:diff", "add_colour_to_widgets", "--model=Widget")
    assert diff.returncode == 0, diff.stdout + diff.stderr
    alter = next(p for p in migration_files(proj) if p.name.endswith("_add_colour_to_widgets.py")).read_text()
    assert '"colour"' in alter
    assert run("migrate").returncode == 0
    assert "No changes" not in run("migrate:status").stdout

    again = run("migrate:diff", "noop_changes", "--model=Widget")
    assert again.returncode == 0
    assert "no changes detected" in next(p for p in migration_files(proj) if p.name.endswith("_noop_changes.py")).read_text()


def test_tooling_errors_are_reported_cleanly(project):
    proj, run = project
    assert run("make:migration", "create_x_table", "--model=Nope").returncode == 1
    assert "Cannot load model" in run("make:migration", "create_x_table", "--model=Nope").stdout
    assert run("make:migration", "bad name").returncode != 0
    assert run("migrate:diff", "x").returncode == 1                                     # --model is required
    assert run("migrate:diff", "x;y", "--model=User").returncode == 1                  # unsafe name
    assert run("migrate:diff", "x", "--model=Nope").returncode == 1
    (proj / "app/models/widget.py").write_text(MODEL_V1)
    missing = run("migrate:diff", "x", "--model=Widget")                                # the widgets table does not exist
    assert missing.returncode == 1 and "does not exist" in missing.stdout
    exists = run("migrate:diff", "sync_users", "--model=User")
    assert exists.returncode == 0, exists.stdout + exists.stderr
    assert run("migrate:diff", "sync_users", "--model=User").returncode == 1            # duplicate name refused
    assert run("make:migration", "create_x_table", "--model=User").returncode == 0
    assert run("make:migration", "create_x_table", "--model=User").returncode == 1      # duplicate name refused
