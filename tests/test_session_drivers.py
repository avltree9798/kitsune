"""The same login / flash / CSRF-token flow against every session driver."""
import secrets

import pytest

from app.models.user import User

DRIVERS = ["array", "file", "database", "cache-memory", "cache-redis", "cookie"]


@pytest.fixture(params=DRIVERS)
async def configured(request, app, client, tmp_path):
    cfg = app.make("config")
    driver = request.param
    if driver == "file":
        cfg.set("session.files", str(tmp_path / "sessions"))
    if driver.startswith("cache"):
        cfg.set("session.store", driver.split("-")[1])
        cfg.set("cache.stores.redis.port", 56379)
        cfg.set("cache.stores.redis.prefix", f"s{secrets.token_hex(3)}:")
        cfg.set("session.driver", "cache")
    else:
        cfg.set("session.driver", driver)
    yield driver
    await app.make("cache").close()


@pytest.fixture
async def alice(app):
    return await User.create({"name": "Alice", "email": "alice@example.com", "password": app.make("hash").make("secret-pw")})


async def test_login_flash_and_logout_work_on_every_driver(configured, client, alice):
    bad = await client.post("/login", data={"email": "alice@example.com", "password": "nope"}, headers={"Referer": "http://testserver/login"})
    bad.assert_redirect("/login")
    await client.assert_session_has_errors("email")
    (await client.get("/login")).assert_see("do not match our records").assert_see('value="alice@example.com"')
    (await client.get("/login")).assert_dont_see("do not match our records")             # flash lives one request

    (await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw"})).assert_redirect("/dashboard")
    (await client.get("/dashboard")).assert_ok().assert_see("Hello Alice")
    await client.assert_session_has("login_web", alice.id)
    first = (await client.session())["_token"]
    (await client.get("/dashboard")).assert_ok()
    assert (await client.session())["_token"] == first                                    # the CSRF token is stable within a session

    await client.post("/logout")
    (await client.get("/dashboard")).assert_redirect("/login")


async def test_session_id_changes_on_login_and_old_id_is_destroyed(configured, client, alice):
    if configured == "cookie":
        pytest.skip("the cookie driver has no server-side id to destroy")
    await client.get("/login")
    old_plain = client.plain_cookie("kitsune_session")
    await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw"})
    assert client.plain_cookie("kitsune_session").split(".")[0] != old_plain.split(".")[0]
    mgr = client.app.make("session")
    import inspect

    stale = mgr.handler().read(mgr.unsign(old_plain))
    stale = await stale if inspect.isawaitable(stale) else stale
    assert stale == ""                                                                    # fixation defence: the pre-login session is gone


async def test_unknown_session_driver_is_a_clear_error(app):
    app.make("config").set("session.driver", "carrier-pigeon")
    with pytest.raises(ValueError, match="Unsupported session driver"):
        app.make("session").handler()


async def test_cookie_driver_survives_garbage_cookies(app, client):
    app.make("config").set("session.driver", "cookie")
    for junk in ("!!!not-base64!!!", "", "e30"):                                          # e30 == "{}" without padding
        client.set_cookie("kitsune_session_data", app.make("crypt").encrypt_string(junk) if junk else "")
        (await client.get("/login")).assert_ok()
    client.set_cookie("kitsune_session_data", "unencrypted-forgery")
    (await client.get("/login")).assert_ok()                                              # rejected by EncryptCookies, fresh session
