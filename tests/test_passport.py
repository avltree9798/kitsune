"""The OAuth 2.0 server: every grant, PKCE, rotation, replay protection, scopes, middleware, commands and the JWT guard."""
import base64
import datetime as dt
import hashlib
import io
import json
import re
import time
from urllib.parse import parse_qs, urlparse

import pytest

from kitsune.auth.passport import AccessToken, AuthCode, Client, OAuthError, Passport, RefreshToken
from kitsune.console.command import Output
from kitsune.facades import Route
from kitsune.support import jwt
from app.models.user import User
from passport_models import PassportUser

REDIRECT = "https://app.example.com/callback"


@pytest.fixture(scope="module")
def rsa():
    return jwt.generate_rsa_keys(2048)


@pytest.fixture
async def oauth(app, client, rsa):
    config = app.make("config")
    config.set("passport.private_key", rsa[0].decode())
    config.set("passport.public_key", rsa[1].decode())
    config.set("auth.providers.passport_users", {"driver": "model", "model": "passport_models.PassportUser"})
    config.set("auth.guards.api", {"driver": "passport", "provider": "passport_users"})
    app.make("auth")._guards.pop("api", None)
    passport = app.make("passport")
    passport.tokens_can({"read": "Read your data", "write": "Change your data"})
    Route.get("/api/pme", lambda request: _me(request)).middleware("auth:api")
    Route.get("/api/needs-read", lambda: {"ok": 1}).middleware("auth:api", "scopes:read")
    Route.get("/api/needs-both", lambda: {"ok": 1}).middleware("auth:api", "scopes:read,write")
    Route.get("/api/needs-any", lambda: {"ok": 1}).middleware("auth:api", "scope:read,write")
    Route.get("/api/machine", lambda request: {"client": request.state.oauth_client_id}).middleware("client")
    Route.get("/api/machine-read", lambda: {"ok": 1}).middleware("client:read")
    Route.get("/api/user-only-scopes", lambda: {"ok": 1}).middleware("scopes:read")
    Route.get("/api/user-only-any", lambda: {"ok": 1}).middleware("scope:read")
    return passport


async def _me(request):
    user = await request.user()
    return {"id": user.id, "can_read": user.token_can("read"), "cant_write": user.token_cant("write"), "token": user.token().id[:6] if user.token() else None}


async def post_token(client, **form):
    return await client.post_json("/oauth/token", form)


async def make_user(password="secret-pw"):
    from kitsune.facades import Hash

    return await PassportUser.create({"name": "Ann", "email": "ann@example.com", "password": Hash.make(password)})


def pkce():
    verifier = "v" * 64
    return verifier, base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


async def authorisation_code(client, oauth, user, oauth_client, scope="read", state="xyz", challenge=None, method="S256"):
    client.acting_as(user)
    params = {"client_id": oauth_client.id, "redirect_uri": REDIRECT, "response_type": "code", "scope": scope, "state": state}
    if challenge:
        params.update(code_challenge=challenge, code_challenge_method=method)
    shown = await client.get_json("/oauth/authorize", params=params)
    if shown.status_code == 302:                                                                          # the user already consented to these scopes: no prompt
        return parse_qs(urlparse(shown.headers["location"]).query)
    shown.assert_ok()
    approved = await client.post("/oauth/authorize")
    approved.assert_redirect()
    return parse_qs(urlparse(approved.headers["location"]).query)


# ---- client credentials ------------------------------------------------------------------------------------------------------------------------------
async def test_client_credentials_grant_and_the_client_middleware(oauth, client):
    machine, secret = await oauth.create_client("Machine")
    assert secret and (await Client.find(machine.id)).secret == hashlib.sha256(secret.encode()).hexdigest() and "secret" not in machine.to_dict()
    response = await post_token(client, grant_type="client_credentials", client_id=machine.id, client_secret=secret, scope="read")
    response.assert_ok().assert_header("cache-control", "no-store")
    body = response.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] > 14 * 86400 and "refresh_token" not in body
    claims = jwt.decode(body["access_token"], oauth._key("public"))
    assert claims["aud"] == machine.id and claims["scopes"] == ["read"] and claims["sub"] == ""
    client.with_token(body["access_token"])
    (await client.get_json("/api/machine")).assert_ok().assert_json({"client": machine.id})
    (await client.get_json("/api/machine-read")).assert_ok()
    other = await post_token(client, grant_type="client_credentials", client_id=machine.id, client_secret=secret)
    client.with_token(other.json()["access_token"])
    (await client.get_json("/api/machine-read")).assert_unauthorised()                                  # token lacks the scope
    (await client.get_json("/api/pme")).assert_unauthorised()                                           # no user behind a client token
    (await client.get_json("/api/user-only-scopes")).assert_unauthorised()
    (await client.get_json("/api/user-only-any")).assert_unauthorised()


async def test_client_authentication_failures_and_basic_auth(oauth, client):
    machine, secret = await oauth.create_client("Machine")
    for form in ({"client_id": machine.id, "client_secret": "wrong"}, {"client_id": machine.id}, {"client_id": "nope", "client_secret": secret}, {"client_secret": secret}):
        r = await post_token(client, grant_type="client_credentials", **form)
        r.assert_unauthorised().assert_json({"error": "invalid_client"})
        assert r.headers["www-authenticate"].startswith("Basic")
    basic = "Basic " + base64.b64encode(f"{machine.id}:{secret}".encode()).decode()
    (await client.post_json("/oauth/token", {"grant_type": "client_credentials"}, headers={"Authorization": basic})).assert_ok()
    (await client.post_json("/oauth/token", {"grant_type": "client_credentials"}, headers={"Authorization": "Basic A"})).assert_unauthorised()      # not valid base64
    revoked = await Client.find(machine.id)
    revoked.revoked = True
    await revoked.save()
    (await post_token(client, grant_type="client_credentials", client_id=machine.id, client_secret=secret)).assert_unauthorised()
    (await post_token(client, grant_type="telepathy", client_id=machine.id, client_secret=secret)).assert_status(400).assert_json({"error": "unsupported_grant_type"})
    (await client.post_json("/oauth/token", {})).assert_status(400)
    public, _ = await oauth.create_client("SPA", REDIRECT, confidential=False)
    (await post_token(client, grant_type="client_credentials", client_id=public.id)).assert_unauthorised().assert_json({"error": "unauthorized_client"})


async def test_scope_validation_and_defaults(oauth, client):
    machine, secret = await oauth.create_client("Machine")
    (await post_token(client, grant_type="client_credentials", client_id=machine.id, client_secret=secret, scope="read admin")).assert_status(400).assert_json({"error": "invalid_scope"})
    oauth.app.make("config").set("passport.default_scopes", ["read"])
    claims = jwt.decode((await post_token(client, grant_type="client_credentials", client_id=machine.id, client_secret=secret)).json()["access_token"], oauth._key("public"))
    assert claims["scopes"] == ["read"]
    assert [s.id for s in oauth.scopes] == ["read", "write"]
    (await client.get_json("/oauth/scopes")).assert_json([{"id": "read", "description": "Read your data"}, {"id": "write", "description": "Change your data"}])


# ---- authorisation code with PKCE -----------------------------------------------------------------------------------------------------------------------
async def test_authorisation_code_flow_with_pkce_end_to_end(oauth, client):
    user = await make_user()
    spa, _ = await oauth.create_client("SPA", REDIRECT, confidential=False)
    verifier, challenge = pkce()
    query = await authorisation_code(client, oauth, user, spa, "read write", "state-1", challenge)
    assert query["state"] == ["state-1"] and len(query["code"][0]) > 60
    code = query["code"][0]
    assert await AuthCode.find(code) is None and (await AuthCode.find(hashlib.sha256(code.encode()).hexdigest())).scopes == '["read", "write"]'
    client.set_cookie("probe", "x")
    response = await post_token(client, grant_type="authorization_code", client_id=spa.id, redirect_uri=REDIRECT, code=code, code_verifier=verifier)
    response.assert_ok()
    tokens = response.json()
    assert tokens["refresh_token"] and jwt.decode(tokens["access_token"], oauth._key("public"))["sub"] == str(user.id)
    client.with_token(tokens["access_token"])
    (await client.get_json("/api/pme")).assert_ok().assert_json({"id": user.id, "can_read": True, "cant_write": False})
    (await client.get_json("/api/needs-both")).assert_ok()
    (await post_token(client, grant_type="authorization_code", client_id=spa.id, redirect_uri=REDIRECT, code=code, code_verifier=verifier)).assert_status(400).assert_json({"error": "invalid_grant"})


async def test_code_verifier_redirect_and_replay_checks(oauth, client):
    user = await make_user()
    spa, _ = await oauth.create_client("SPA", REDIRECT, confidential=False)
    verifier, challenge = pkce()
    for kwargs, expected in (({"code_verifier": "wrong"}, "invalid_grant"), ({}, "invalid_grant"), ({"code_verifier": verifier, "redirect_uri": "https://evil.example/cb"}, "invalid_grant")):
        code = (await authorisation_code(client, oauth, user, spa, "read", "s", challenge))["code"][0]
        form = {"grant_type": "authorization_code", "client_id": spa.id, "redirect_uri": REDIRECT, "code": code, **kwargs}
        (await post_token(client, **form)).assert_status(400).assert_json({"error": expected})
        (await post_token(client, **{**form, "code_verifier": verifier})).assert_status(400)           # the code was burnt by the failed attempt
    code = (await authorisation_code(client, oauth, user, spa, "read", "s", challenge))["code"][0]
    (await post_token(client, grant_type="authorization_code", client_id=spa.id, redirect_uri=REDIRECT, code="not-a-code", code_verifier=verifier)).assert_status(400)
    (await post_token(client, grant_type="authorization_code", client_id=spa.id, redirect_uri=REDIRECT, code=None, code_verifier=verifier)).assert_status(400)
    stored = await AuthCode.find(hashlib.sha256(code.encode()).hexdigest())
    stored.expires_at = dt.datetime.now() - dt.timedelta(minutes=1)
    await stored.save()
    (await post_token(client, grant_type="authorization_code", client_id=spa.id, redirect_uri=REDIRECT, code=code, code_verifier=verifier)).assert_status(400)
    other, _ = await oauth.create_client("Other", REDIRECT, confidential=False)
    code = (await authorisation_code(client, oauth, user, spa, "read", "s", challenge))["code"][0]
    (await post_token(client, grant_type="authorization_code", client_id=other.id, redirect_uri=REDIRECT, code=code, code_verifier=verifier)).assert_status(400)   # another client's code


async def test_plain_pkce_confidential_clients_and_state(oauth, client):
    user = await make_user()
    web, secret = await oauth.create_client("Web", REDIRECT)
    query = await authorisation_code(client, oauth, user, web, "read", None)
    assert "state" not in query
    (await post_token(client, grant_type="authorization_code", client_id=web.id, client_secret=secret, redirect_uri=REDIRECT, code=query["code"][0])).assert_ok()
    query = await authorisation_code(client, oauth, user, web, "read", "s", "plainverifier", "plain")
    (await post_token(client, grant_type="authorization_code", client_id=web.id, client_secret=secret, redirect_uri=REDIRECT, code=query["code"][0], code_verifier="plainverifier")).assert_ok()
    public, _ = await oauth.create_client("NoPkce", REDIRECT, confidential=False)
    record = await AuthCode.create({"id": hashlib.sha256(b"c").hexdigest(), "user_id": str(user.id), "client_id": public.id, "scopes": "[]", "revoked": False, "redirect_uri": REDIRECT})
    (await post_token(client, grant_type="authorization_code", client_id=public.id, redirect_uri=REDIRECT, code="c")).assert_status(400).assert_json({"error": "invalid_grant"})


async def test_authorisation_request_validation_and_consent(oauth, client):
    user = await make_user()
    web, secret = await oauth.create_client("Web", REDIRECT)
    spa, _ = await oauth.create_client("SPA", REDIRECT, confidential=False)
    client.acting_as(user)
    base = {"client_id": web.id, "redirect_uri": REDIRECT, "response_type": "code", "scope": "read"}
    for change, error in (({"client_id": "nope"}, "invalid_client"), ({"redirect_uri": "https://evil.example/cb"}, "invalid_request"), ({"redirect_uri": REDIRECT + "/x"}, "invalid_request"),
                          ({"redirect_uri": ""}, "invalid_request"), ({"response_type": "token"}, "unsupported_response_type"), ({"scope": "root"}, "invalid_scope"),
                          ({"code_challenge": "c", "code_challenge_method": "MD5"}, "invalid_request")):
        (await client.get_json("/oauth/authorize", params={**base, **change})).assert_json({"error": error})
    (await client.get_json("/oauth/authorize", params={**base, "client_id": spa.id})).assert_json({"error": "invalid_request"})       # public client without PKCE
    shown = await client.get_json("/oauth/authorize", params=base)
    shown.assert_json({"client": {"id": web.id, "name": "Web"}, "scopes": [{"id": "read", "description": "Read your data"}]})
    html = await client.get("/oauth/authorize", params=base)
    html.assert_ok().assert_see("is requesting permission").assert_see("Read your data").assert_see("Authorise")
    denied = await client.delete("/oauth/authorize")
    assert parse_qs(urlparse(denied.headers["location"]).query)["error"] == ["access_denied"]
    (await client.delete("/oauth/authorize")).assert_status(400)
    (await client.post("/oauth/authorize")).assert_status(400)
    await client.get_json("/oauth/authorize", params={**base, "redirect_uri": REDIRECT})


async def test_previous_consent_and_skip_authorisation(oauth, client):
    user = await make_user()
    web, secret = await oauth.create_client("Web", REDIRECT + "?fixed=1")
    client.acting_as(user)
    params = {"client_id": web.id, "redirect_uri": REDIRECT + "?fixed=1", "response_type": "code", "scope": "read", "state": "s"}
    first = await client.get_json("/oauth/authorize", params=params)
    first.assert_ok()
    await client.post("/oauth/authorize")
    issued = await oauth.issue(web, str(user.id), ["read"])
    auto = await client.get("/oauth/authorize", params=params)                                           # an unexpired token with these scopes exists: no consent page
    auto.assert_redirect()
    assert "fixed=1&code=" in auto.headers["location"] and "state=s" in auto.headers["location"]
    wider = await client.get_json("/oauth/authorize", params={**params, "scope": "read write"})
    assert "scopes" in wider.json()                                                                      # more scopes than before: ask again
    oauth.app.make("config").set("passport.skip_authorization", True)
    assert (await client.get("/oauth/authorize", params={**params, "scope": "read write"})).status_code == 302


# ---- password and refresh ---------------------------------------------------------------------------------------------------------------------------
async def test_password_grant(oauth, client):
    await make_user()
    legacy, secret = await oauth.create_client("Legacy", password=True)
    ordinary, ordinary_secret = await oauth.create_client("Ordinary")
    ok = await post_token(client, grant_type="password", client_id=legacy.id, client_secret=secret, username="ann@example.com", password="secret-pw", scope="read")
    ok.assert_ok()
    assert ok.json()["refresh_token"]
    for username, password in (("ann@example.com", "wrong"), ("nobody@example.com", "secret-pw"), ("", "")):
        (await post_token(client, grant_type="password", client_id=legacy.id, client_secret=secret, username=username, password=password)).assert_status(400).assert_json({"error": "invalid_grant"})
    (await post_token(client, grant_type="password", client_id=ordinary.id, client_secret=ordinary_secret, username="ann@example.com", password="secret-pw")).assert_unauthorised().assert_json({"error": "unauthorized_client"})


async def test_refresh_tokens_rotate_and_narrow_scopes(oauth, client):
    user = await make_user()
    legacy, secret = await oauth.create_client("Legacy", password=True)
    first = (await post_token(client, grant_type="password", client_id=legacy.id, client_secret=secret, username="ann@example.com", password="secret-pw", scope="read write")).json()
    refreshed = await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token=first["refresh_token"], scope="read")
    refreshed.assert_ok()
    second = refreshed.json()
    assert second["refresh_token"] != first["refresh_token"] and jwt.decode(second["access_token"], oauth._key("public"))["scopes"] == ["read"]
    client.with_token(first["access_token"])
    (await client.get_json("/api/pme")).assert_unauthorised()                                           # the old access token died with the rotation
    client.with_token(second["access_token"])
    (await client.get_json("/api/pme")).assert_ok()
    (await client.get_json("/api/needs-both")).assert_forbidden().assert_json({"message": "Invalid scope(s) provided."})
    (await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token=first["refresh_token"])).assert_status(400).assert_json({"error": "invalid_grant"})
    (await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token=second["refresh_token"], scope="admin")).assert_status(400).assert_json({"error": "invalid_scope"})
    (await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token=second["refresh_token"], scope="write")).assert_status(400)
    kept = await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token=second["refresh_token"])
    kept.assert_ok()                                                                                      # no scope parameter: the scopes carry over unchanged
    assert jwt.decode(kept.json()["access_token"], oauth._key("public"))["scopes"] == ["read"]
    second = kept.json()
    (await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token="garbage")).assert_status(400)
    (await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret)).assert_status(400)
    other, other_secret = await oauth.create_client("Other", password=True)
    third = (await post_token(client, grant_type="password", client_id=legacy.id, client_secret=secret, username="ann@example.com", password="secret-pw")).json()
    (await post_token(client, grant_type="refresh_token", client_id=other.id, client_secret=other_secret, refresh_token=third["refresh_token"])).assert_status(400)    # another client's refresh token
    expired = await RefreshToken.find(hashlib.sha256(third["refresh_token"].encode()).hexdigest())
    expired.expires_at = dt.datetime.now() - dt.timedelta(days=1)
    await expired.save()
    (await post_token(client, grant_type="refresh_token", client_id=legacy.id, client_secret=secret, refresh_token=third["refresh_token"])).assert_status(400)


# ---- bearer validation ---------------------------------------------------------------------------------------------------------------------------------
async def test_bearer_tokens_are_checked_against_signature_expiry_revocation_and_the_client(oauth, client, rsa):
    user = await make_user()
    legacy, secret = await oauth.create_client("Legacy", password=True)
    issued = (await post_token(client, grant_type="password", client_id=legacy.id, client_secret=secret, username="ann@example.com", password="secret-pw", scope="read")).json()
    bearer = issued["access_token"]
    client.with_token(bearer)
    (await client.get_json("/api/pme")).assert_ok()
    other_private, _ = jwt.generate_rsa_keys(2048)
    forged = jwt.encode(jwt.decode(bearer, rsa[1]), other_private)
    for bad in (forged, bearer[:-4] + "AAAA", "garbage", "", jwt.encode({"jti": "nope", "exp": time.time() + 60}, rsa[0]), jwt.encode({"jti": "x", "exp": time.time() - 60}, rsa[0])):
        client.with_header("Authorization", f"Bearer {bad}")
        (await client.get_json("/api/pme")).assert_unauthorised()
    token_id = jwt.decode(bearer, rsa[1])["jti"]
    row = await AccessToken.find(token_id)
    row.expires_at = dt.datetime.now() - dt.timedelta(seconds=5)
    await row.save()
    client.with_token(bearer)
    (await client.get_json("/api/pme")).assert_unauthorised()
    row.expires_at = dt.datetime.now() + dt.timedelta(days=1)
    await row.save()
    (await client.get_json("/api/pme")).assert_ok()
    legacy.revoked = True
    await legacy.save()
    (await client.get_json("/api/pme")).assert_unauthorised()                                           # a revoked client takes its tokens with it
    legacy.revoked = False
    await legacy.save()
    row.revoked = True
    await row.save()
    (await client.get_json("/api/pme")).assert_unauthorised()
    row.revoked = False
    row.user_id = "99999"
    await row.save()
    (await client.get_json("/api/pme")).assert_unauthorised()                                           # the user was deleted
    await legacy.delete()
    (await client.get_json("/api/pme")).assert_unauthorised()


async def test_scope_middleware_variants(oauth, client):
    user = await make_user()
    legacy, secret = await oauth.create_client("Legacy", password=True)

    async def token_for(scope):
        return (await post_token(client, grant_type="password", client_id=legacy.id, client_secret=secret, username="ann@example.com", password="secret-pw", scope=scope)).json()["access_token"]

    client.with_token(await token_for("read"))
    (await client.get_json("/api/needs-read")).assert_ok()
    (await client.get_json("/api/needs-any")).assert_ok()
    (await client.get_json("/api/needs-both")).assert_forbidden()
    client.with_token(await token_for("write"))
    (await client.get_json("/api/needs-read")).assert_forbidden()
    (await client.get_json("/api/needs-any")).assert_ok()
    client.with_token(await token_for(""))
    (await client.get_json("/api/needs-any")).assert_forbidden()                                        # a token with no scopes at all
    client.with_token("")
    (await client.get_json("/api/needs-read")).assert_unauthorised()
    (await client.get_json("/api/user-only-scopes")).assert_unauthorised()
    (await client.get_json("/api/user-only-any")).assert_unauthorised()
    client.with_token(await token_for("read"))
    for path in ("/api/user-only-scopes", "/api/user-only-any"):
        (await client.get_json(path)).assert_ok()


# ---- personal access tokens, listing and revocation -------------------------------------------------------------------------------------------------------
async def test_personal_access_tokens(oauth, client):
    user = await make_user()
    with pytest.raises(RuntimeError, match="passport:client --personal"):
        await user.create_token("cli")
    await oauth.create_client("Personal", personal=True)
    issued = await user.create_token("cli", ["read"])
    assert issued.token.name == "cli" and (issued.token.expires_at - dt.datetime.now()).days >= 179
    client.with_token(issued.access_token)
    (await client.get_json("/api/pme")).assert_ok().assert_json({"id": user.id, "can_read": True})
    wildcard = await user.create_token("all", ["*"])
    client.with_token(wildcard.access_token)
    (await client.get_json("/api/needs-both")).assert_ok()
    unscoped = await user.create_token("none")
    assert unscoped.token.scope_list == []
    with pytest.raises(OAuthError, match="invalid, unknown, or malformed"):
        await user.create_token("bad", ["admin"])
    assert user.token() is None and user.token_cant("read")
    listed = await client.get_json("/oauth/tokens")
    listed.assert_ok()
    assert {t["name"] for t in listed.json()} == {"cli", "all", "none"}
    victim = issued.token.id
    (await client.delete_json(f"/oauth/tokens/{victim}")).assert_status(204)
    assert (await AccessToken.find(victim)).revoked is True
    (await client.delete_json("/oauth/tokens/nonexistent")).assert_not_found()
    stranger = await PassportUser.create({"name": "Eve", "email": "eve@example.com", "password": "x"})
    foreign = await stranger.create_token("theirs")
    (await client.delete_json(f"/oauth/tokens/{foreign.token.id}")).assert_not_found()                  # you cannot revoke somebody else's token


# ---- keys, commands, housekeeping -----------------------------------------------------------------------------------------------------------------------
async def test_keys_command_clients_command_and_purge(app, client, tmp_path):
    config = app.make("config")
    app.base_path = lambda *p: str(tmp_path.joinpath(*p))
    app.storage_path = lambda *p: str(tmp_path.joinpath("storage", *p))

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        code = await app.make("console").run(list(argv), out)
        return code, out.stream.getvalue()

    with pytest.raises(RuntimeError, match="passport:keys"):
        app.make("passport")._key("private")
    code, text = await run("passport:keys", "--length=2048")
    assert code == 0 and (tmp_path / "storage" / "oauth-private.key").stat().st_mode & 0o777 == 0o600
    assert app.make("passport")._key("public").startswith(b"-----BEGIN PUBLIC KEY")
    assert (await run("passport:keys"))[0] == 1 and (await run("passport:keys", "--force", "--length=2048"))[0] == 0
    code, text = await run("passport:client", "--name=Dashboard", "--redirect_uri=https://x.test/cb")
    assert code == 0 and "Client ID:" in text and "Client secret:" in text
    code, text = await run("passport:client", "--personal")
    assert "Client secret:" in text and (await Client.where("personal_access_client", True).first()).name == "Personal Access Client"
    code, text = await run("passport:client", "--public", "--password", "--name=Mobile")
    assert "Client secret" not in text and (await Client.where("name", "Mobile").first()).password_client is True
    now = dt.datetime.now()
    await AccessToken.create({"id": "t-old", "client_id": "c", "revoked": False, "expires_at": now - dt.timedelta(days=1)})
    await AccessToken.create({"id": "t-revoked", "client_id": "c", "revoked": True, "expires_at": now + dt.timedelta(days=1)})
    await AccessToken.create({"id": "t-live", "client_id": "c", "revoked": False, "expires_at": now + dt.timedelta(days=1)})
    await AuthCode.create({"id": "a-old", "user_id": "1", "client_id": "c", "revoked": False, "expires_at": now - dt.timedelta(days=1)})
    await RefreshToken.create({"id": "r-revoked", "access_token_id": "t-revoked", "revoked": True, "expires_at": now + dt.timedelta(days=1)})
    code, text = await run("passport:purge", "--revoked")
    assert code == 0 and "2 record(s)" in text and await AccessToken.find("t-revoked") is None and await RefreshToken.find("r-revoked") is None
    code, text = await run("passport:purge")
    assert code == 0 and await AccessToken.find("t-live") is not None and await AccessToken.find("t-old") is None and await AuthCode.find("a-old") is None
    code, text = await run("passport:purge", "--expired")
    assert "0 record(s)" in text


async def test_provider_configuration_and_route_prefix(tmp_path, rsa):
    from kitsune.foundation import Application

    quiet = Application.configure(tmp_path / "quiet").with_config({"session.driver": "array", "passport.routes": False, "passport.migrations": False}).create()
    quiet.register("kitsune.auth.passport.PassportServiceProvider")
    assert quiet.migration_paths == [] and not quiet.make("router").has_route("passport.token")
    prefixed = Application.configure(tmp_path / "prefixed").with_config({"session.driver": "array", "passport.prefix": "/auth/oauth/"}).create()
    prefixed.register("kitsune.auth.passport.PassportServiceProvider")
    assert prefixed.make("router").url("passport.token") == "/auth/oauth/token" and prefixed.make("config").get("auth.guards.api")["driver"] == "passport"


async def test_oauth_error_class_and_unauthenticated_guard(oauth, client):
    error = OAuthError("invalid_grant", "bad", 418)
    assert (error.error, error.description, error.status_code) == ("invalid_grant", "bad", 418)
    assert await oauth.app.make("auth").guard("api").user() is None
    assert await oauth.validate_bearer("garbage") is None
