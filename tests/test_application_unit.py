"""The application object: paths, environment, providers, startup/shutdown, the ASGI entry points and the builder."""
import asyncio
import os

import pytest

from kitsune.foundation import Application, ServiceProvider
from kitsune.foundation.application import LimitedReceive
from kitsune.http.exceptions import HttpException


def bare(tmp_path, **config):
    return Application.configure(tmp_path / "bare").with_config({"session.driver": "array", **config}).create()


def test_paths_and_environment_helpers(tmp_path):
    app = bare(tmp_path, **{"app.env": "local", "app.debug": True})
    base = str(tmp_path / "bare")
    assert app.base_path() == base and app.base_path("a", "b") == f"{base}/a/b"
    assert app.config_path("x.py") == f"{base}/config/x.py" and app.database_path() == f"{base}/database" and app.storage_path("logs") == f"{base}/storage/logs"
    assert app.resource_path("views") == f"{base}/resources/views" and app.public_path() == f"{base}/public" and app.bootstrap_path() == f"{base}/bootstrap" and app.app_path() == f"{base}/app"
    assert app.resolve_path(None) is None and app.resolve_path(":memory:") == ":memory:" and app.resolve_path("/abs/x") == "/abs/x" and app.resolve_path("rel/x") == f"{base}/rel/x"
    assert app.environment() == "local" and app.environment("local", "testing") is True and app.environment("production") is False
    assert app.is_local() and not app.is_production() and not app.running_unit_tests() and app.debug is True and not app.running_in_console()
    app.make("config").set("app.env", "production")
    assert app.is_production() and not app.is_local() and Application.get_instance() is app
    app.make("config").set("app.env", "testing")
    assert app.running_unit_tests()
    app.console_mode = True
    assert app.running_in_console()


def test_provider_registration_rules(tmp_path):
    events = []

    class Probe(ServiceProvider):
        def register(self):
            events.append("register")

        def boot(self):
            events.append("boot")

    app = bare(tmp_path)
    first = app.register(Probe)
    assert app.register(Probe) is first and events == ["register", "boot"]                 # a class is registered once; the app is already booted
    instance = Probe(app)
    assert app.register(instance) is instance and events.count("register") == 2
    app.boot()                                                                              # booting again does nothing
    assert events.count("boot") == 2
    fresh = Application.configure(tmp_path / "late").with_config({"session.driver": "array"}).create()
    fresh._booted = False
    late = Probe(fresh)
    fresh.register(late)
    assert events[-1] == "register"                                                         # not booted yet, so not booted by register()
    fresh.boot()
    assert events[-1] == "boot"


def test_providers_can_be_registered_by_dotted_path(tmp_path):
    app = bare(tmp_path)
    provider = app.register("kitsune.foundation.providers.FoundationServiceProvider")
    assert provider is app.register("kitsune.foundation.providers.FoundationServiceProvider") and type(provider).__name__ == "FoundationServiceProvider"


async def test_startup_runs_once_even_when_concurrent_and_rolls_back_on_failure(tmp_path):
    log = []

    class Good(ServiceProvider):
        async def startup(self):
            log.append("good-up")
            await asyncio.sleep(0.01)

        async def shutdown(self):
            log.append("good-down")

    class Broken(ServiceProvider):
        async def startup(self):
            raise RuntimeError("cannot start")

    class BrokenShutdown(ServiceProvider):
        async def startup(self):
            log.append("fragile-up")

        async def shutdown(self):
            log.append("fragile-down")
            raise RuntimeError("shutdown failed too")

    app = bare(tmp_path)
    app.register(Good)
    await asyncio.gather(app.ensure_started(), app.ensure_started(), app.ensure_started())
    assert log == ["good-up"] and app._started
    await app.shutdown()
    await app.shutdown()                                                                    # a second shutdown is a no-op
    assert log == ["good-up", "good-down"] and not app._started

    failing = bare(tmp_path / "x")
    failing.register(BrokenShutdown)
    failing.register(Good)
    failing.register(Broken)
    log.clear()
    with pytest.raises(RuntimeError, match="cannot start"):
        await failing.ensure_started()
    assert not failing._started and "good-down" in log and "fragile-down" in log             # everything already started was undone, despite one undo failing


async def asgi(app, scope, *messages):
    inbox, sent = list(messages), []

    async def receive():
        return inbox.pop(0)

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    return sent


async def test_lifespan_protocol(tmp_path):
    app = bare(tmp_path)
    sent = await asgi(app, {"type": "lifespan"}, {"type": "lifespan.startup"}, {"type": "lifespan.shutdown"})
    assert [m["type"] for m in sent] == ["lifespan.startup.complete", "lifespan.shutdown.complete"] and not app._started

    class Broken(ServiceProvider):
        async def startup(self):
            raise RuntimeError("no database")

    bad = bare(tmp_path / "bad")
    bad.register(Broken)
    sent = await asgi(bad, {"type": "lifespan"}, {"type": "lifespan.startup"})
    assert sent[0]["type"] == "lifespan.startup.failed" and "no database" in sent[0]["message"]


async def test_http_requests_are_size_limited_and_malformed_bodies_render_as_errors(app, client):
    app.make("config").set("app.max_request_size", 100)
    r = await client.post_json("/api/posts", {"title": "x" * 500})
    r.assert_status(413)
    r = await client.post("/anything", content=b"x" * 50, headers={"Content-Type": "application/json", "Content-Length": "5000"})
    r.assert_status(413)
    app.make("config").set("app.max_request_size", 16 * 1024 * 1024)
    r = await client.post("/anything", content=b"this is not multipart", headers={"Content-Type": "multipart/form-data; boundary=zz", "Accept": "application/json"})
    r.assert_status(400)


async def test_limited_receive_counts_streamed_bytes():
    chunks = [{"type": "http.request", "body": b"abcd", "more_body": True}, {"type": "http.request", "body": b"efgh"}, {"type": "http.disconnect"}]

    async def receive():
        return chunks.pop(0)

    limited = LimitedReceive(receive, 6)
    assert (await limited())["body"] == b"abcd"
    with pytest.raises(HttpException) as e:
        await limited()
    assert e.value.status_code == 413
    assert (await limited())["type"] == "http.disconnect"                                       # non-body messages are never counted


def test_environment_specific_dotenv_overrides_the_base_file(tmp_path, monkeypatch):
    base = tmp_path / "envapp"
    base.mkdir()
    (base / ".env").write_text("APP_NAME=Base\nSHARED=base\n")
    (base / ".env.staging").write_text("SHARED=staging\n")
    monkeypatch.delenv("SHARED", raising=False)
    monkeypatch.delenv("APP_NAME", raising=False)
    monkeypatch.setenv("APP_ENV", "staging")
    app = Application.configure(base).with_config({"session.driver": "array"}).create()
    assert os.environ["SHARED"] == "staging" and os.environ["APP_NAME"] == "Base"
    monkeypatch.setenv("APP_ENV", "absent")
    monkeypatch.delenv("SHARED")
    Application.configure(base).with_config({"session.driver": "array"}).create()
    assert os.environ["SHARED"] == "base"


def test_builder_hooks_and_config_listed_providers(tmp_path):
    seen = []

    class Listed(ServiceProvider):
        def register(self):
            seen.append("listed")

    class Extra(ServiceProvider):
        def register(self):
            seen.append("extra")

    (tmp_path / "hooks" / "routes").mkdir(parents=True)
    for name in ("web", "api", "console"):
        (tmp_path / "hooks" / "routes" / f"{name}.py").write_text("")
    builder = Application.configure(tmp_path / "hooks").with_providers([Extra]).with_config({"session.driver": "array", "app.providers": [Listed]})
    builder.with_middleware(lambda registry: seen.append(("middleware", type(registry).__name__))).with_exceptions(lambda handler: seen.append(("exceptions", type(handler).__name__)))
    builder.with_routing(web="routes/web.py", api="routes/api.py", commands="routes/console.py", health="/up", api_prefix="v1")
    app = builder.create()
    assert "extra" in seen and "listed" in seen and ("middleware", "MiddlewareRegistry") in seen and ("exceptions", "ExceptionHandler") in seen
    assert app.route_files["api_prefix"] == "v1"
