"""CORS, rate-limit objects, throttling, proxies and maintenance mode, called directly."""
import json

import pytest

from kitsune.http.exceptions import HttpException, ThrottleRequestsException
from kitsune.http.middleware import HandleCors, Limit, PreventRequestsDuringMaintenance, ThrottleRequests, TrustProxies, _peer_in
from kitsune.http.request import Request
from kitsune.http.response import Response


async def passthrough(request):
    return Response("through")


def req(app, method="GET", path="/api/x", headers=None, client=("203.0.113.1", 1)):
    scope = Request.create(path, method, "", {"host": "testserver", **(headers or {})}).scope | {"app": app, "client": client}
    return Request(scope)


async def test_cors_decisions(app):
    cors = HandleCors(app)
    config = app.make("config")
    config.set("cors", {"paths": ["api/*"], "allowed_origins": ["https://ok.test"], "allowed_methods": ["GET", "POST"], "allowed_headers": ["X-A"], "max_age": 600,
                         "exposed_headers": ["X-Out"], "supports_credentials": True})
    assert (await cors.handle(req(app), passthrough)).headers.get("access-control-allow-origin") is None                      # no Origin header
    assert (await cors.handle(req(app, headers={"origin": "https://ok.test"}, path="/web/x"), passthrough)).headers.get("access-control-allow-origin") is None
    assert (await cors.handle(req(app, headers={"origin": "https://evil.test"}), passthrough)).headers.get("access-control-allow-origin") is None
    r = await cors.handle(req(app, headers={"origin": "https://ok.test"}), passthrough)
    assert r.headers["access-control-allow-origin"] == "https://ok.test" and r.headers["access-control-allow-credentials"] == "true" and r.headers["access-control-expose-headers"] == "X-Out" and r.headers["vary"] == "Origin"
    pre = await cors.handle(req(app, "OPTIONS", headers={"origin": "https://ok.test", "access-control-request-method": "PUT"}), passthrough)
    assert pre.status_code == 204 and pre.headers["access-control-allow-methods"] == "GET, POST" and pre.headers["access-control-allow-headers"] == "X-A" and pre.headers["access-control-max-age"] == "600"
    config.set("cors", {"paths": ["api/*"], "allowed_origins": ["*"], "allowed_methods": ["*"], "allowed_headers": ["*"]})
    pre = await cors.handle(req(app, "OPTIONS", headers={"origin": "https://any.test", "access-control-request-method": "PUT", "access-control-request-headers": "X-Z"}), passthrough)
    assert pre.headers["access-control-allow-methods"] == "PUT" and pre.headers["access-control-allow-headers"] == "X-Z" and "access-control-max-age" not in pre.headers
    plain = await cors.handle(req(app, headers={"origin": "https://any.test"}), passthrough)
    assert plain.headers["access-control-allow-origin"] == "*" and "access-control-allow-credentials" not in plain.headers and "access-control-expose-headers" not in plain.headers
    options_without_preflight = await cors.handle(req(app, "OPTIONS", headers={"origin": "https://any.test"}), passthrough)
    assert options_without_preflight.status_code == 200


def test_limit_constructors():
    assert (Limit.per_second(5).max_attempts, Limit.per_second(5).decay_seconds) == (5, 1)
    assert Limit.per_minute(5).decay_seconds == 60 and Limit.per_hour(5).decay_seconds == 3600 and Limit.per_day(5).decay_seconds == 86400
    assert Limit.none().max_attempts > 10**9 and Limit.per_minute(1).by(42).key == "42"


async def test_throttle_middleware_variants(app, client):
    throttle = ThrottleRequests(app)
    limiter = app.make("rate.limiter")
    request = req(app)
    with pytest.raises(KeyError, match="Rate limiter \\[ghost\\] is not defined"):
        await throttle.handle(request, passthrough, "ghost")
    limiter.for_("one", lambda r: Limit.per_minute(1).by("only-one"))
    assert (await throttle.handle(request, passthrough, "one")).headers["x-ratelimit-remaining"] == "0"
    with pytest.raises(ThrottleRequestsException) as e:
        await throttle.handle(request, passthrough, "one")
    assert e.value.headers["X-RateLimit-Limit"] == "1" and int(e.value.headers["Retry-After"]) >= 0

    def custom(r, headers):
        return Response("slow down", 429, headers)

    limiter.for_("several", lambda r: [Limit.per_minute(5).by("c2"), Limit.per_minute(9).by("c3")])
    assert (await throttle.handle(request, passthrough, "several")).headers["x-ratelimit-limit"] == "9"
    limit = Limit.per_minute(0).by("c4")
    limit.response_callback = custom
    limiter.for_("callback", lambda r: limit)
    assert (await throttle.handle(request, passthrough, "callback")).status_code == 429
    limiter.for_("none", lambda r: [])
    assert (await throttle.handle(request, passthrough, "none")).headers.get("x-ratelimit-limit") is None
    assert (await throttle.handle(request, passthrough, "2", "0.5")).headers["x-ratelimit-limit"] == "2"
    assert (await throttle.handle(req(app, path="/other"), passthrough)).headers["x-ratelimit-limit"] == "60"


async def test_trusted_proxy_headers(app):
    proxies = TrustProxies(app)
    config = app.make("config")
    config.set("app.trusted_proxies", ["10.0.0.0/8"])

    async def seen(request):
        return Response(f"{request.url.scheme}://{request.headers.get('host')}")

    forwarded = {"x-forwarded-proto": "https, http", "x-forwarded-host": "shop.test:8443"}
    assert (await proxies.handle(req(app, headers=forwarded, client=("10.1.1.1", 1)), seen)).body == b"https://shop.test:8443"
    assert (await proxies.handle(req(app, headers=forwarded, client=("203.0.113.9", 1)), seen)).body == b"http://testserver"
    assert (await proxies.handle(req(app, headers={"x-forwarded-proto": "ftp", "x-forwarded-host": "bad host!"}, client=("10.1.1.1", 1)), seen)).body == b"http://testserver"
    assert (await proxies.handle(req(app, headers={"x-forwarded-host": "[::1]:8000"}, client=("10.1.1.1", 1)), seen)).body == b"http://[::1]:8000"
    config.set("app.trusted_proxies", ["*"])
    assert (await proxies.handle(req(app, headers=forwarded, client=("203.0.113.9", 1)), seen)).body == b"https://shop.test:8443"
    config.set("app.trusted_proxies", ["not-a-network"])
    assert (await proxies.handle(req(app, headers=forwarded, client=("10.1.1.1", 1)), seen)).body == b"http://testserver"
    assert await proxies.handle(req(app, client=None), seen)
    assert _peer_in("10.0.0.1", [__import__("ipaddress").ip_network("10.0.0.0/8")]) and not _peer_in("garbage", [__import__("ipaddress").ip_network("10.0.0.0/8")])


async def test_maintenance_mode_variants(app, tmp_path):
    from pathlib import Path

    maintenance = PreventRequestsDuringMaintenance(app)
    flag = Path(app.storage_path("framework", "down"))
    flag.parent.mkdir(parents=True, exist_ok=True)
    try:
        flag.write_text("{not json")
        with pytest.raises(HttpException) as e:
            await maintenance.handle(req(app), passthrough)
        assert e.value.status_code == 503
        flag.write_text(json.dumps({"status": 503, "retry": 30, "refresh": 5}))
        json_reply = await maintenance.handle(req(app, headers={"accept": "application/json"}), passthrough)
        assert json_reply.status_code == 503 and json_reply.headers["retry-after"] == "30" and json_reply.headers["refresh"] == "5"
        flag.write_text(json.dumps({"render": "welcome", "status": 503}))
        assert (await maintenance.handle(req(app), passthrough)).status_code == 503
        flag.write_text(json.dumps({"render": "no.such.view"}))
        with pytest.raises(HttpException):
            await maintenance.handle(req(app), passthrough)
        flag.write_text(json.dumps({"redirect": "/elsewhere"}))
        assert (await maintenance.handle(req(app), passthrough)).headers["location"] == "/elsewhere"
        flag.write_text(json.dumps({"except": ["health"]}))
        assert (await maintenance.handle(req(app, path="/health"), passthrough)).body == b"through"
        app.make("config").set("app.maintenance_except", ["status/*"])
        assert (await maintenance.handle(req(app, path="/status/db"), passthrough)).body == b"through"
        flag.write_text(json.dumps({"secret": "open-sesame"}))
        bypass = await maintenance.handle(req(app, path="/open-sesame"), passthrough)
        cookie = bypass.headers["set-cookie"].split(";")[0]
        assert bypass.status_code == 302 and cookie.startswith("kitsune_maintenance=")
        assert (await maintenance.handle(req(app, headers={"cookie": cookie}), passthrough)).body == b"through"
        with pytest.raises(HttpException):
            await maintenance.handle(req(app, headers={"cookie": "kitsune_maintenance=forged"}), passthrough)
    finally:
        flag.unlink(missing_ok=True)
    assert (await maintenance.handle(req(app), passthrough)).body == b"through"
