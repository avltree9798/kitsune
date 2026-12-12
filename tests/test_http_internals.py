"""Terminable middleware, deferred work, priority sorting, maintenance mode, trusted hosts/proxies and body-size limits."""
import io
import json

import pytest

from kitsune.console.command import Output
from kitsune.facades import Route
from kitsune.http import Request
from kitsune.http.context import defer
from kitsune.http.middleware import PreventRequestsDuringMaintenance
from kitsune.queue import Job
from kitsune.session import StartSession

EVENTS: list = []


@pytest.fixture(autouse=True)
def reset():
    EVENTS.clear()


class Timing:
    async def handle(self, request, nxt, *params):
        EVENTS.append("handle")
        response = await nxt(request)
        EVENTS.append("handled")
        return response

    def terminate(self, request, response):
        EVENTS.append(("terminate", response.status_code))


class Exploding:
    async def handle(self, request, nxt, *params):
        return await nxt(request)

    async def terminate(self, request, response):
        raise RuntimeError("terminate failed")


async def test_terminable_middleware_runs_after_the_response_and_errors_never_surface(app, client):
    Route.get("/term", lambda: {"ok": True}).middleware(Timing, Exploding)
    r = await client.get_json("/term")
    r.assert_ok()
    assert EVENTS == ["handle", "handled", ("terminate", 200)]


async def test_deferred_callbacks_run_after_the_response(app, client):
    async def later():
        EVENTS.append("deferred-async")

    @Route.get("/defer")
    async def view():
        defer(lambda: EVENTS.append("deferred"))
        defer(later)
        defer(lambda: 1 / 0)                                   # a failing callback must not break the others or the response
        EVENTS.append("handler")
        return {"ok": 1}

    (await client.get_json("/defer")).assert_ok()
    assert EVENTS == ["handler", "deferred", "deferred-async"]
    with pytest.raises(RuntimeError, match="handling a request"):
        defer(lambda: None)


class AfterJob(Job):
    async def handle(self):
        EVENTS.append("job")


async def test_dispatch_after_response(app, client):
    app.make("config").set("queue.default", "memory")

    @Route.get("/after")
    async def view():
        AfterJob.dispatch().after_response()
        return {"queued": await app.make("queue").size()}

    (await client.get_json("/after")).assert_json({"queued": 0})                      # not queued yet, while the handler runs...
    assert await app.make("queue").size() == 1                                         # ...queued once the response was sent


async def test_priority_sorting_starts_the_session_before_auth_whatever_the_route_says(app, client):
    seen = []
    registry = app.make("middleware.registry")
    resolved = registry.expand(["auth", "web"])
    names = [getattr(t, "__name__", str(t)) for t, _ in resolved]
    assert names.index("StartSession") < names.index("Authenticate")                   # `auth` was listed first, but the session starts first
    assert names.index("EncryptCookies") < names.index("StartSession")

    class A:
        pass

    class B:
        pass

    registry.priority([B, A])
    order = [t for t, _ in registry.expand([A, B])]
    assert order == [B, A]                                                             # prioritised classes are re-ordered among their slots
    registry.append_to_priority(Timing)
    registry.prepend_to_priority(Exploding)
    assert registry.priority_list[0] is Exploding and registry.priority_list[-1] is Timing
    Route.get("/prio", lambda request: {"user": bool(request.has_session())}).middleware("auth", "web")
    (await client.get("/prio")).assert_redirect("/login")                              # works: auth ran with a live session


# ---- maintenance mode ----------------------------------------------------------------------------------------------------------------
async def run(app, *argv):
    out = Output(io.StringIO(), colour=False)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


@pytest.fixture
def maintenance(app, tmp_path):
    app.make("config").set("app.key", app.make("config").get("app.key"))
    app.storage_path = lambda *p: str(tmp_path.joinpath(*p))
    yield tmp_path / "framework" / "down"


async def test_maintenance_mode_blocks_with_503_retry_after_and_json(app, client, maintenance):
    assert (await run(app, "down", "--retry=60", "--refresh=15"))[0] == 0 and maintenance.exists()
    r = await client.get("/")
    r.assert_status(503)
    assert r.headers["retry-after"] == "60" and r.headers["refresh"] == "15" and "Service Unavailable" in r.text
    (await client.get_json("/api/ping")).assert_status(503).assert_json({"message": "Service Unavailable"})
    assert "now live" in (await run(app, "up"))[1] and not maintenance.exists()
    (await client.get("/")).assert_ok()
    assert "already up" in (await run(app, "up"))[1]


async def test_maintenance_secret_bypass_except_paths_redirect_and_render(app, client, maintenance):
    await run(app, "down", "--secret=open-sesame", "--except=up", "--except=api/*")
    (await client.get("/")).assert_status(503)
    (await client.get("/up")).assert_ok()                                              # excluded path
    (await client.get_json("/api/ping")).assert_ok()
    bypass = await client.get("/open-sesame")
    bypass.assert_redirect("/")
    assert "kitsune_maintenance" in bypass.headers["set-cookie"]
    (await client.get("/")).assert_ok()                                                # the cookie now lets this browser in
    client.forget_cookie("kitsune_maintenance")
    client.set_cookie("kitsune_maintenance", "forged")
    (await client.get("/")).assert_status(503)                                         # a forged cookie does not

    await run(app, "down", "--redirect=https://status.example.com")
    (await client.get("/")).assert_redirect("https://status.example.com")
    await run(app, "down", "--render=errors.503", "--status=503")
    assert (await client.get("/")).status_code == 503
    maintenance.write_text("{broken json")                                             # a corrupt file still means "down"
    (await client.get("/")).assert_status(503)
    code, text = await run(app, "down", "--secret=../etc")
    assert code == 1 and "secret may only contain" in text


# ---- hosts, proxies, limits ------------------------------------------------------------------------------------------------------------------
async def test_trusted_hosts_defeat_host_header_poisoning(app, client):
    cfg = app.make("config")
    (await client.get("/up", headers={"Host": "evil.example.net"})).assert_ok()          # nothing configured: anything goes
    cfg.set("app.trusted_hosts", ["testserver", "*.example.com", "example.com"])
    (await client.get("/up")).assert_ok()
    (await client.get("/up", headers={"Host": "api.example.com"})).assert_ok()
    (await client.get("/up", headers={"Host": "example.com:8080"})).assert_ok()
    (await client.get("/up", headers={"Host": "evil.example.net"})).assert_status(400)
    (await client.get("/up", headers={"Host": "example.com.evil.net"})).assert_status(400)
    (await client.get("/up", headers={"Host": "[::1]"})).assert_status(400)


async def test_forwarded_headers_are_honoured_only_from_trusted_proxies(app, client):
    @Route.get("/who")
    async def who(request: Request):
        return {"scheme": request.url.scheme, "host": request.url.hostname, "ip": request.ip(), "secure": request.secure()}

    spoof = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "public.example.com", "X-Forwarded-For": "203.0.113.9"}
    untrusted = await client.get_json("/who", headers=spoof)
    untrusted.assert_json({"scheme": "http", "host": "testserver", "ip": "127.0.0.1", "secure": False})        # ignored: no proxies configured
    app.make("config").set("app.trusted_proxies", ["127.0.0.1"])
    trusted = await client.get_json("/who", headers=spoof)
    trusted.assert_json({"scheme": "https", "host": "public.example.com", "ip": "203.0.113.9", "secure": True})
    (await client.get_json("/who", headers={"X-Forwarded-Host": "bad host!", "X-Forwarded-Proto": "javascript"})).assert_json({"scheme": "http", "host": "testserver"})
    app.make("config").set("app.trusted_proxies", ["10.0.0.0/8"])
    (await client.get_json("/who", headers=spoof)).assert_json({"scheme": "http", "ip": "127.0.0.1"})         # peer is not in the trusted range
    app.make("config").set("app.trusted_proxies", ["*"])
    (await client.get_json("/who", headers=spoof)).assert_json({"scheme": "https"})
    app.make("config").set("app.trusted_proxies", ["not-a-network", "127.0.0.1"])
    (await client.get_json("/who", headers=spoof)).assert_json({"ip": "203.0.113.9"})                          # a bad entry is skipped, not fatal


async def test_oversized_and_malformed_bodies_get_clean_errors(app, client):
    @Route.post("/upload")
    async def upload(request: Request):
        return {"keys": sorted(request.all())}

    app.make("config").set("app.max_request_size", 1000)
    (await client.post_json("/upload", {"a": "x" * 200})).assert_ok()
    big = await client.request("POST", "/upload", json={"a": "x" * 5000}, headers={"Accept": "application/json"})
    big.assert_status(413).assert_json({"message": "Payload Too Large"})                                   # declared Content-Length
    async def stream():
        for _ in range(10):
            yield b"x" * 400

    chunked = await client.request("POST", "/upload", content=stream(), headers={"Content-Type": "application/json", "Accept": "application/json"})
    chunked.assert_status(413)                                                                             # streamed, no Content-Length
    app.make("config").set("app.max_request_size", 10_000_000)
    bad = await client.request("POST", "/upload", content=b"--nope\r\ngarbage", headers={"Content-Type": "multipart/form-data; boundary=BOUND", "Accept": "application/json"})
    bad.assert_status(400)
    missing_boundary = await client.request("POST", "/upload", content=b"x", headers={"Content-Type": "multipart/form-data", "Accept": "application/json"})
    assert missing_boundary.status_code in (400, 422)
