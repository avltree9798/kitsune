"""Sessions, login/logout, flash + old input + errors, redirects, and CSRF."""
import re

import pytest

from app.models.user import User


@pytest.fixture
async def alice(app):
    return await User.create({"name": "Alice", "email": "alice@example.com", "password": app.make("hash").make("secret-pw")})


async def test_guest_is_redirected_to_the_named_login_route(client):
    (await client.get("/dashboard")).assert_redirect("/login")


async def test_wrong_credentials_redirect_back_with_errors_and_old_input(client, alice):
    r = await client.post("/login", data={"email": "alice@example.com", "password": "nope"}, headers={"Referer": "http://testserver/login"})
    r.assert_redirect("/login")
    await client.assert_session_has_errors("email")
    page = await client.get("/login")
    page.assert_ok().assert_see("These credentials do not match our records.").assert_see('value="alice@example.com"')
    # flashed data lives for exactly one more request
    (await client.get("/login")).assert_dont_see("These credentials do not match")


async def test_validation_failure_on_a_web_route_redirects_back_with_errors(client):
    r = await client.post("/login", data={"email": "not-an-email"}, headers={"Referer": "http://testserver/login"})
    r.assert_redirect("/login")
    await client.assert_session_has_errors("email", "password")
    (await client.get("/login")).assert_see("must be a valid email address")


async def test_login_then_dashboard_then_logout(client, alice):
    (await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw"})).assert_redirect("/dashboard")
    (await client.get("/dashboard")).assert_ok().assert_see("Hello Alice")
    (await client.get("/login")).assert_redirect("/")                 # `guest` middleware keeps logged-in users out
    (await client.post("/logout")).assert_redirect("/")
    (await client.get("/dashboard")).assert_redirect("/login")


async def test_session_id_is_regenerated_on_login(client, alice):
    await client.get("/login")
    before = client.plain_cookie("kitsune_session")
    await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw"})
    after = client.plain_cookie("kitsune_session")
    assert before and after and before.split(".")[0] != after.split(".")[0]   # defeats session fixation


async def test_session_cookie_is_httponly_samesite_and_signed(client):
    r = await client.get("/login")
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    raw, plain = client.cookie("kitsune_session"), client.plain_cookie("kitsune_session")
    assert raw != plain and raw.startswith("gAAAA")           # encrypted in the browser...
    assert len(plain.split(".")[0]) == 40 and "." in plain    # ...and a signed id inside


async def test_tampered_session_cookie_gets_a_fresh_session(client, alice):
    await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw"})
    client.set_cookie("kitsune_session", "A" * 40 + ".forged")
    (await client.get("/dashboard")).assert_redirect("/login")


async def test_csrf_is_enforced_outside_the_testing_environment(app, client):
    app.make("config").set("app.env", "production")
    r = await client.post("/login", data={"email": "a@b.co", "password": "x"})
    r.assert_status(419)
    page = await client.get("/login")
    token = re.search(r'name="_token" value="([^"]+)"', page.text).group(1)
    ok = await client.post("/login", data={"_token": token, "email": "a@b.co", "password": "x"})
    ok.assert_redirect("/login")           # past CSRF, then fails validation/credentials: back to the form
    header = await client.post("/login", data={"email": "a@b.co", "password": "x"}, headers={"X-CSRF-TOKEN": token})
    header.assert_redirect("/login")
    bad = await client.post("/login", data={"_token": token + "x", "email": "a@b.co", "password": "x"})
    bad.assert_status(419)
