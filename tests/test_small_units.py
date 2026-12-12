"""Small remaining behaviours: cache edge cases, facades, cookies, storage boot, HTTP client response and fakes."""
import httpx
import pytest

from kitsune.cache.stores import DatabaseStore
from kitsune.client import HttpResponse
from kitsune.foundation import Application
from kitsune.http.cookies import EncryptCookies
from kitsune.http.request import Request
from kitsune.http.response import Response
from kitsune.support.facade import Facade


async def test_database_cache_dialects_and_races(app, client):
    from pyloquent.exceptions import QueryException

    store = DatabaseStore(app.make("db"), "cache", None)

    class Grammar:
        pass

    for name, expected in (("MySQLGrammar", ("`", "SIGNED")), ("PostgresGrammar", ('"', "BIGINT")), ("SQLiteGrammar", ('"', "INTEGER"))):
        class Conn:
            grammar = type(name, (), {})()

        store.db = type("Db", (), {"connection": lambda self, c=None, _c=Conn: _c()})()
        assert store._sql_dialect() == expected
    store.db = app.make("db")

    class Loser:
        def where(self, *a):
            return self

        async def first(self):
            return None

        async def insert(self, row):
            raise QueryException("duplicate key", "", [])

    original = store._q
    store._q = lambda: Loser()
    assert await store.add("raced", 1, 60) is False
    assert await store._add_unlocked("raced", 1, 60) is False
    store._q = original
    assert await store.add("fresh", 1, 60) is True and await store.add("fresh", 2, 60) is False


async def test_cache_add_with_an_expired_ttl_never_stores(app, client):
    cache = app.make("cache")
    assert await cache.add("k", 1, 0) is False and await cache.add("k", 1, -5) is False and await cache.get("k") is None
    assert await cache.add("k", 1, 60) is True


def test_facade_swap_and_missing_application():
    class Thing(Facade):
        accessor = "thing"

    saved_app, saved_fakes = Facade._app, Facade._fakes
    try:
        Facade._app, Facade._fakes = None, {}
        with pytest.raises(RuntimeError, match="facade root has not been set"):
            Thing.anything
        sentinel = type("Fake", (), {"hello": lambda self: "swapped"})()
        Thing.swap(sentinel)
        assert Thing.get_facade_root() is sentinel and Thing.hello() == "swapped"
        Thing.clear_resolved_instance()
        assert Thing.accessor not in Facade._fakes
        with pytest.raises(AttributeError):
            Thing.__wrapped__
        Facade.set_facade_application("app-object")
        assert Facade.get_facade_application() == "app-object" and Facade._fakes == {}
    finally:
        Facade._app, Facade._fakes = saved_app, saved_fakes


async def test_http_client_response_exposes_headers_and_body():
    response = HttpResponse(httpx.Response(201, content=b"raw", headers={"X-A": "1"}))
    assert response.status == 201 and response.body == b"raw" and response.headers["x-a"] == "1"


async def test_encrypt_cookies_skip_list_and_tampering(app):
    crypt = app.make("crypt")

    class Cookies(EncryptCookies):
        except_ = ["plain"]

    middleware = Cookies(app)
    app.make("config").set("session.encrypt_except", ["also_plain"])
    request = Request(Request.create("/", headers={"cookie": f"plain=1; also_plain=2; good={crypt.encrypt_string('secret')}; forged=nonsense"}).scope | {"app": app})
    seen = {}

    async def nxt(req):
        seen.update(req.cookies)
        return Response("ok")

    await middleware.handle(request, nxt)
    assert seen == {"plain": "1", "also_plain": "2", "good": "secret"}


def test_storage_provider_registers_no_route_without_served_disks(tmp_path):
    app = Application.configure(tmp_path / "plain").with_config({"session.driver": "array", "filesystems.disks": {"local": {"driver": "local", "root": str(tmp_path / "s")}}}).create()
    assert not app.make("router").has_route("storage.serve")


def test_fake_disk_hides_private_attributes(app):
    fake = app.make("filesystem").fake("scratch")
    with pytest.raises(AttributeError):
        fake._private
    assert app.make("filesystem").disk("scratch") is fake
