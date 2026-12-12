"""Application start-up and shutdown: lazy connections and clean rollback after a failed start."""
import sys
import threading

import pytest

from kitsune.foundation import Application, ServiceProvider


def build(tmp_path, providers=(), extra=None):
    cfg = tmp_path / "config"
    cfg.mkdir(exist_ok=True)
    (cfg / "database.py").write_text(
        'config = {"default": "sqlite", "connections": {"sqlite": {"driver": "sqlite", "database": ":memory:"},'
        '"mysql": {"driver": "mysql", "host": "127.0.0.1", "database": "x", "username": "u"}}}\n'
    )
    return Application.configure(tmp_path).with_providers(list(providers)).with_config(extra or {"session.driver": "array"}).create()


async def test_only_the_default_connection_is_opened_at_startup(tmp_path):
    app = build(tmp_path)          # a mysql connection is configured; aiomysql need not be installed
    await app.ensure_started()
    try:
        assert app.make("db").connection().is_connected()
        with pytest.raises(Exception):
            app.make("db").connection("mysql")          # not opened
    finally:
        await app.shutdown()


async def test_preload_opts_extra_connections_in(tmp_path):
    app = build(tmp_path, extra={"database.preload": ["sqlite"], "session.driver": "array"})
    await app.ensure_started()
    await app.shutdown()


class Exploding(ServiceProvider):
    async def startup(self) -> None:
        raise RuntimeError("boom")


async def test_a_failed_startup_closes_what_it_already_opened(tmp_path):
    app = build(tmp_path, providers=[Exploding])
    before = threading.active_count()
    with pytest.raises(RuntimeError, match="boom"):
        await app.ensure_started()
    assert not app.make("db").manager._connections.get("sqlite") or not app.make("db").manager._connections["sqlite"].is_connected()
    assert threading.active_count() <= before          # no leaked aiosqlite worker thread
    assert app._started is False
