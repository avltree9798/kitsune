"""``refresh_database``: the first test on a server migrates it, later ones only truncate, and a drifted schema is rebuilt."""
import importlib.util

import pytest

from conftest import FIXTURE
from kitsune.testing import make_client, refresh_database
from app.models.user import User


def load_app(database: str, monkeypatch):
    monkeypatch.setenv("KITSUNE_TEST_SQLITE_FILE", database)
    monkeypatch.setenv("KITSUNE_TEST_DB", "file")
    spec = importlib.util.spec_from_file_location("fixture_bootstrap", FIXTURE / "bootstrap" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


async def test_a_known_schema_is_truncated_and_a_drifted_one_rebuilt(tmp_path, monkeypatch):
    import kitsune.testing as helpers

    monkeypatch.setattr(helpers, "_MIGRATED", {})
    truncations = []
    real = helpers.truncate_all

    async def spy(app):
        truncations.append(1)
        await real(app)

    monkeypatch.setattr(helpers, "truncate_all", spy)
    database = str(tmp_path / "server.sqlite")

    async with make_client(load_app(database, monkeypatch)):                                          # the first test on a server migrates it
        await User.create({"name": "A", "email": "a@example.com", "password": "x"})
        assert await User.count() == 1
    assert truncations == []

    async with make_client(load_app(database, monkeypatch)) as second:                                # same server, same migrations: truncate only
        assert truncations == [1] and await User.count() == 0
        assert (await User.create({"name": "B", "email": "b@example.com", "password": "x"})).id == 1  # identity columns restart too
        await real(second.app)
        assert await User.count() == 0
        await real(second.app)                                                                        # nothing left to empty

    drifted = load_app(database, monkeypatch)
    await drifted.ensure_started()
    await drifted.make("schema").drop_if_exists("articles")
    await drifted.shutdown()
    async with make_client(load_app(database, monkeypatch)) as rebuilt:                               # a missing table forces the full rebuild
        assert truncations == [1] and "articles" in await rebuilt.app.make("schema").get_tables()


async def test_in_memory_databases_are_always_built_fresh(app):
    from kitsune.testing import _server_key

    if _server_key(app) is not None:
        pytest.skip("this is about in-memory SQLite, the default; MySQL and PostgreSQL are servers")
    try:
        await refresh_database(app)
        await refresh_database(app)
        assert await User.count() == 0
    finally:
        await app.shutdown()                                                                          # a started application owns a database thread
