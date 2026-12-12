"""Crypt, encrypted and queued cookies, signed URLs and remember-me."""
import base64
import datetime as dt
import os
import time

import pytest

from kitsune.facades import Crypt, Route, URL
from kitsune.http import Request
from kitsune.http.cookies import Cookie, cookie, forget_cookie, queue_cookie
from kitsune.support.crypt import DecryptException, MissingKeyException, derive, parse_key
from app.models.user import User


# ---- Crypt -----------------------------------------------------------------------------------------------------------
def test_crypt_round_trips_values_and_rejects_tampering(app):
    token = Crypt.encrypt({"a": [1, 2], "b": "ü"})
    assert Crypt.decrypt(token) == {"a": [1, 2], "b": "ü"} and Crypt.decrypt_string(Crypt.encrypt_string("hi")) == "hi"
    assert Crypt.encrypt("x") != Crypt.encrypt("x")                      # random IV every time
    with pytest.raises(DecryptException):
        Crypt.decrypt(token[:-4] + "AAAA")
    for junk in ("", "not-a-token", "gAAAA" + "x" * 50):
        with pytest.raises(DecryptException):
            Crypt.decrypt_string(junk)
    with pytest.raises(DecryptException):                                # valid ciphertext of non-JSON text
        Crypt.decrypt(Crypt.encrypt_string("{not json"))


def test_crypt_supports_key_rotation_and_reports_missing_keys(app):
    old = Crypt.encrypt("secret")
    config = app.make("config")
    previous = config.get("app.key")
    config.set("app.key", "base64:" + base64.b64encode(os.urandom(32)).decode())
    with pytest.raises(DecryptException):
        Crypt.decrypt(old)                                               # a new key alone cannot read the old data
    config.set("app.previous_keys", [previous])
    assert Crypt.decrypt(old) == "secret"                                # ...but it can while the old key is listed
    rotated = Crypt.rotate(old)
    config.set("app.previous_keys", [])
    assert Crypt.decrypt(rotated) == "secret"
    config.set("app.key", None)
    with pytest.raises(MissingKeyException):
        Crypt.encrypt("x")


def test_key_parsing_and_derivation():
    assert parse_key("plain-secret") == b"plain-secret" and len(parse_key("base64:" + base64.b64encode(b"k" * 32).decode())) == 32
    with pytest.raises(MissingKeyException):
        parse_key(None)
    with pytest.raises(MissingKeyException):
        parse_key("base64:!!!not-base64")
    assert derive(b"k", "a") != derive(b"k", "b") and derive(b"k", "a") == derive(b"k", "a") and len(derive(b"k", "a")) == 32


# ---- encrypted & queued cookies -------------------------------------------------------------------------------------------
async def test_cookies_are_encrypted_and_tampered_ones_are_ignored(app, client):
    @Route.middleware("web").get("/set")
    async def set_it():
        from kitsune.http import response

        return response.json({"ok": 1}).with_cookie(cookie("theme", "dark", 60))

    @Route.middleware("web").get("/read")
    async def read_it(request: Request):
        return {"theme": request.cookies.get("theme")}

    await client.get_json("/set")
    stored = client.cookie("theme")
    assert stored and stored != "dark" and stored.startswith("gAAAA")
    (await client.get_json("/read")).assert_json({"theme": "dark"})
    middle = len(stored) // 2
    client.set_cookie("theme", stored[:middle] + ("A" if stored[middle] != "A" else "B") + stored[middle + 1:])
    (await client.get_json("/read")).assert_json({"theme": None})        # tampered: treated as absent
    client.set_cookie("theme", "dark")                                    # an unencrypted forgery is also rejected
    (await client.get_json("/read")).assert_json({"theme": None})


async def test_queued_cookies_apply_to_whatever_response_is_produced(app, client):
    @Route.get("/queue")
    async def queue():
        queue_cookie(Cookie("seen", "yes", 5, http_only=False))
        queue_cookie(cookie("flag", "1"))
        return {"queued": True}

    @Route.get("/forget")
    async def forget():
        queue_cookie(forget_cookie("flag"))
        return {}

    r = await client.get_json("/queue")
    assert client.cookie("seen") and client.cookie("flag")
    assert "HttpOnly" not in next(h for h in r.response.headers.get_list("set-cookie") if h.startswith("seen="))
    await client.get_json("/forget")
    assert client.cookie("flag") is None
    with pytest.raises(RuntimeError, match="during a request"):
        queue_cookie(cookie("x", "y"))


# ---- signed URLs ---------------------------------------------------------------------------------------------------------------
async def test_signed_urls_reject_tampering_missing_signatures_and_expiry(app, client):
    Route.get("/invite/{id}", lambda id: {"invite": id}).middleware("signed").name("invite")
    url = URL.signed_route("invite", {"id": 7})
    assert url.startswith("http://localhost:8000/invite/7?signature=")
    path = url.replace("http://localhost:8000", "")
    (await client.get_json(path)).assert_ok().assert_json({"invite": "7"})
    (await client.get_json("/invite/7")).assert_forbidden()                                  # no signature
    (await client.get_json(path.replace("/invite/7", "/invite/8"))).assert_forbidden()      # tampered path
    (await client.get_json(path[:-3] + "000")).assert_forbidden()                            # forged signature
    (await client.get_json(path + "&extra=1")).assert_forbidden()                            # extra parameter


async def test_temporary_signed_urls_expire(app, client):
    Route.get("/dl/{id}", lambda id: {"id": id}).middleware("signed").name("dl")
    live = URL.temporary_signed_route("dl", 60, {"id": 1}).replace("http://localhost:8000", "")
    (await client.get_json(live)).assert_ok()
    expired = URL.temporary_signed_route("dl", dt.timedelta(seconds=-5), {"id": 1}).replace("http://localhost:8000", "")
    (await client.get_json(expired)).assert_forbidden()
    forged = live.replace(f"expires={live.split('expires=')[1].split('&')[0]}", f"expires={int(time.time()) + 10 ** 7}")
    (await client.get_json(forged)).assert_forbidden()                                      # extending the expiry breaks the signature
    (await client.get_json(live.replace("expires=", "expires=x"))).assert_forbidden()


async def test_signature_ignores_the_host_but_not_the_path_or_query(app, client):
    Route.get("/rel/{id}", lambda id: {"id": id}).middleware("signed").name("rel")
    relative = URL.signed_route("rel", {"id": 3}, absolute=False)
    assert relative.startswith("/rel/3?signature=")
    (await client.get_json(relative)).assert_ok()
    absolute = URL.signed_route("rel", {"id": 3})
    assert absolute.endswith(relative) and absolute.startswith("http://localhost:8000")     # same signature either way
    (await client.get_json(relative, headers={"Host": "other.example.com"})).assert_ok()     # behind a proxy / another domain


# ---- remember me ---------------------------------------------------------------------------------------------------------------
@pytest.fixture
async def alice(app):
    return await User.create({"name": "Alice", "email": "alice@example.com", "password": app.make("hash").make("secret-pw")})


async def test_remember_me_survives_loss_of_the_session_and_logout_revokes_it(app, client, alice):
    await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw", "remember": "1"})
    remember = client.cookie("remember_web")
    assert remember and remember.startswith("gAAAA")
    assert (await User.find(alice.id)).remember_token

    client.set_cookie("kitsune_session", "gone")                         # the session is lost (browser restart)
    (await client.get("/dashboard")).assert_ok().assert_see("Hello Alice")    # ...but the remember cookie logs the user back in

    await client.post("/logout")
    assert client.cookie("remember_web") is None
    client.set_cookie("remember_web", remember)                          # replaying the old cookie after logout
    client.set_cookie("kitsune_session", "gone2")
    (await client.get("/dashboard")).assert_redirect("/login")            # the token was rotated, so it is dead


async def test_remember_cookie_with_wrong_token_or_shape_is_rejected(app, client, alice):
    crypt = app.make("crypt")
    for forged in (f"{alice.id}|wrong", "garbage", f"{alice.id}|", "9999|x"):
        client.set_cookie("remember_web", crypt.encrypt_string(forged))
        client.set_cookie("kitsune_session", "x")
        (await client.get("/dashboard")).assert_redirect("/login")
    client.forget_cookie("remember_web")
    await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw"})   # no remember requested
    assert client.cookie("remember_web") is None and (await User.find(alice.id)).remember_token is None


async def test_logout_rotates_the_token_even_when_the_user_was_not_loaded_earlier_in_the_request(app, client, alice):
    await client.post("/login", data={"email": "alice@example.com", "password": "secret-pw", "remember": "1"})
    before = (await User.find(alice.id)).remember_token
    await client.post("/logout")                  # the logout route never touches request.user()
    after = (await User.find(alice.id)).remember_token
    assert before and after and before != after


async def test_decorator_form_keeps_fluent_group_attributes(app, client):
    @Route.prefix("grp").name("g.").middleware("web").get("/deco")
    async def deco():
        return {"ok": True}

    assert any(r.uri == "/grp/deco" and r.name_prefix == "g." and "web" in r.middleware_list for r in app.make("router").routes)
    (await client.get_json("/grp/deco")).assert_ok()
