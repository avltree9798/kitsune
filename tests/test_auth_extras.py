"""Email verification, password reset, password confirmation, HTTP Basic and session invalidation."""
import datetime as dt
import hashlib
import re
from urllib.parse import urlparse

import pytest

from kitsune.auth import PasswordBroker, VerifyEmail, Verified
from kitsune.facades import Notification as NotificationFacade
from kitsune.facades import Password
from app.models.user import User


@pytest.fixture
async def ann(app, client):
    app.make("config").set("mail.default", "array")
    return await User.create({"name": "Ann", "email": "ann@example.com", "password": app.make("hash").make("old-password-1")})


def mails(app):
    return app.make("mail").mailer().transport.messages


def link_from_mail(app, index=-1):
    html = mails(app)[index][0].get_body(("html",)).get_content()
    return re.search(r'href="([^"]+)"', html).group(1).replace("&amp;", "&")


# ---- email verification -------------------------------------------------------------------------------------------------------------------
async def test_verification_flow_with_a_signed_link(app, client, ann):
    events = []
    app.make("events").listen(Verified, lambda e: events.append(e.user.id))
    client.acting_as(ann)
    assert not ann.has_verified_email()
    (await client.get_json("/verified-only")).assert_forbidden().assert_json({"message": "Your email address is not verified."})
    (await client.get("/verified-only")).assert_redirect("/email/verify")
    (await client.get_json("/email/verify")).assert_ok()
    (await client.post_json("/email/verification-notification")).assert_status(202)
    url = link_from_mail(app)
    path = urlparse(url).path + "?" + urlparse(url).query
    assert "/email/verify/%d/" % ann.id in path and "signature=" in path and "expires=" in path

    tampered = path.replace(f"/{ann.id}/", f"/{ann.id + 1}/")
    (await client.get_json(tampered)).assert_forbidden()                                    # the signature no longer matches
    (await client.get_json(path.replace("signature=", "signature=0"))).assert_forbidden()
    (await client.get_json(path)).assert_ok().assert_json({"message": "Email verified."})
    assert (await User.find(ann.id)).has_verified_email() and events == [ann.id]
    (await client.get_json("/verified-only")).assert_ok()
    (await client.get_json(path)).assert_ok()                                               # idempotent: already verified
    assert events == [ann.id]                                                                # ...and no second event
    (await client.get("/email/verify")).assert_redirect("/")                                 # nothing left to verify
    (await client.post("/email/verification-notification")).assert_redirect("/")


async def test_verification_links_are_bound_to_the_user_and_expire(app, client, ann):
    bo = await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})
    mine = VerifyEmail().verification_url(ann).replace("http://localhost:8000", "")
    client.acting_as(bo)
    (await client.get_json(mine)).assert_forbidden()                                         # Ann's valid link, but Bo is logged in
    assert not (await User.find(bo.id)).has_verified_email() and not (await User.find(ann.id)).has_verified_email()
    app.make("config").set("auth.verification.expire", -1)
    client.acting_as(ann)
    (await client.get_json(VerifyEmail().verification_url(ann).replace("http://localhost:8000", ""))).assert_forbidden()      # expired
    assert await ann.mark_email_as_verified() is True and await ann.mark_email_as_verified() is False


async def test_the_verified_middleware_without_a_notice_route_is_a_403(app, client, ann):
    from kitsune.facades import Route

    Route.get("/only", lambda: "x").middleware("auth", "verified")
    client.acting_as(ann)
    r = await client.get("/only")
    assert r.status_code == 302                                                               # the fixture defines verification.notice
    app.make("router").routes[:] = [x for x in app.make("router").routes if x.name_ != "verification.notice"]
    (await client.get("/only")).assert_forbidden()


# ---- password reset ----------------------------------------------------------------------------------------------------------------------------
async def test_full_password_reset_flow(app, client, ann):
    r = await client.post_json("/forgot-password", {"email": "ann@example.com"})
    r.assert_ok().assert_json({"status": "passwords.sent"})
    url = link_from_mail(app)
    token = re.search(r"/reset-password/([^?]+)", url).group(1)
    assert "email=ann%40example.com" in url or "email=ann@example.com" in url
    stored = await app.make("db").table("password_reset_tokens").where("email", "ann@example.com").first()
    assert stored["token"] != token and stored["token"].startswith("$scrypt$")                # only a hash is stored

    for bad in ({"token": "wrong", "email": "ann@example.com"}, {"token": token, "email": "ghost@example.com"}):
        r = await client.post_json("/reset-password", {**bad, "password": "new-password-9", "password_confirmation": "new-password-9"})
        r.assert_status(422)
    (await client.post_json("/reset-password", {"token": token, "email": "ann@example.com", "password": "short", "password_confirmation": "short"})).assert_json_validation_errors("password")
    ok = await client.post_json("/reset-password", {"token": token, "email": "ann@example.com", "password": "new-password-9", "password_confirmation": "new-password-9"})
    ok.assert_ok().assert_json({"status": "passwords.reset"})
    fresh = await User.find(ann.id)
    assert app.make("hash").check("new-password-9", fresh.password) and not app.make("hash").check("old-password-1", fresh.password)
    again = await client.post_json("/reset-password", {"token": token, "email": "ann@example.com", "password": "another-pass-1", "password_confirmation": "another-pass-1"})
    again.assert_status(422).assert_json({"status": "passwords.token"})                      # a token works exactly once
    assert await app.make("db").table("password_reset_tokens").count() == 0


async def test_reset_requests_are_throttled_and_tokens_expire(app, client, ann):
    broker = app.make("auth.password")
    assert await broker.send_reset_link({"email": "ann@example.com"}) == PasswordBroker.RESET_LINK_SENT
    assert await broker.send_reset_link({"email": "ann@example.com"}) == PasswordBroker.RESET_THROTTLED
    assert await Password.send_reset_link({"email": "nobody@example.com"}) == PasswordBroker.INVALID_USER
    assert len(mails(app)) == 1
    old = dt.datetime.now() - dt.timedelta(minutes=61)
    await app.make("db").table("password_reset_tokens").where("email", "ann@example.com").update({"created_at": old})
    assert await broker.send_reset_link({"email": "ann@example.com"}) == PasswordBroker.RESET_LINK_SENT          # throttle window passed
    token = re.search(r"/reset-password/([^?]+)", link_from_mail(app)).group(1)
    await app.make("db").table("password_reset_tokens").where("email", "ann@example.com").update({"created_at": old})
    assert await broker.token_exists(ann, token) is False                                                      # expired after 60 minutes
    assert await broker.reset({"email": "ann@example.com", "token": token, "password": "x"}, lambda u, p: None) == PasswordBroker.INVALID_TOKEN
    assert await broker.delete_expired() == 1
    assert await broker.token_exists(ann, "anything") is False                                                 # no row at all


async def test_reset_callback_may_be_sync_and_receives_the_user(app, client, ann):
    broker = app.make("auth.password")
    await broker.send_reset_link({"email": "ann@example.com"})
    token = re.search(r"/reset-password/([^?]+)", link_from_mail(app)).group(1)
    seen = []
    assert await broker.reset({"email": "ann@example.com", "token": token, "password": "pw"}, lambda user, pw: seen.append((user.id, pw))) == PasswordBroker.PASSWORD_RESET
    assert seen == [(ann.id, "pw")]


async def test_reset_notification_falls_back_to_a_url_when_no_route_exists(app, client, ann):
    app.make("router").routes[:] = [r for r in app.make("router").routes if r.name_ != "password.reset"]
    await app.make("auth.password").send_reset_link({"email": "ann@example.com"})
    assert "/reset-password/" in link_from_mail(app)


# ---- password confirmation ------------------------------------------------------------------------------------------------------------------------
async def test_password_confirmation_gate(app, client, ann):
    await client.post("/login", data={"email": "ann@example.com", "password": "old-password-1"})
    (await client.get_json("/sensitive")).assert_status(423).assert_json({"message": "Password confirmation required."})
    (await client.get("/sensitive")).assert_redirect("/confirm-password")
    (await client.post_json("/confirm-password", {"password": "wrong"})).assert_status(422)
    (await client.post_json("/confirm-password", {"password": "old-password-1"})).assert_ok()
    (await client.get_json("/sensitive")).assert_ok()
    app.make("config").set("auth.password_timeout", -1)
    (await client.get_json("/sensitive")).assert_status(423)                                  # the confirmation has timed out
    client.forget_cookie("kitsune_session")
    assert await app.make("auth").confirm_password("old-password-1") is False                  # outside a request/without a user: refused


# ---- http basic -------------------------------------------------------------------------------------------------------------------------------------
async def test_http_basic_authentication_is_stateless(app, client, ann):
    import base64

    token = lambda u, p: "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()          # noqa: E731
    ok = await client.get_json("/basic", headers={"Authorization": token("ann@example.com", "old-password-1")})
    ok.assert_ok().assert_json({"email": "ann@example.com"})
    assert client.cookie("login_web") is None and (await client.session()).get("login_web") is None          # nothing was logged in
    for bad in (token("ann@example.com", "nope"), token("ghost@example.com", "x"), "Basic !!!notbase64", "Basic " + base64.b64encode(b"nocolon").decode(), "Bearer abc", ""):
        r = await client.get_json("/basic", headers={"Authorization": bad} if bad else {})
        assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")


# ---- logging out other devices ----------------------------------------------------------------------------------------------------------------------------
async def test_changing_the_password_ends_other_sessions(app, client, ann):
    from kitsune.testing import TestClient

    other = TestClient(app)
    try:
        for c in (client, other):
            await c.post("/login", data={"email": "ann@example.com", "password": "old-password-1"})
            (await c.get_json("/guarded")).assert_ok()
        (await client.post_json("/logout-others", {"password": "wrong"})).assert_ok().assert_json({"done": False})
        (await client.post_json("/logout-others", {"password": "old-password-1"})).assert_json({"done": True})
        (await client.get_json("/guarded")).assert_ok()                                        # this device stays signed in
        (await other.get_json("/guarded")).assert_unauthorised()                                # the other one is signed out
    finally:
        await other.aclose()
