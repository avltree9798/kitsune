"""Every provider's redirect URL, token exchange and user mapping, state/PKCE handling, and a complete sign-in through the application."""
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from kitsune.auth.socialite import (BitbucketProvider, FacebookProvider, GitHubProvider, GitLabProvider, GoogleProvider, InvalidStateException, LinkedInProvider, Provider, SlackProvider,
                                    SocialiteException, SocialiteManager, SocialiteUser, XProvider)
from kitsune.facades import Route, Socialite
from kitsune.http.exceptions import HttpException
from kitsune.http.request import Request
from kitsune.session.store import ArrayHandler, Store

CONFIG = {"client_id": "cid", "client_secret": "csecret", "redirect": "https://app.example.com/callback"}


def client_for(routes, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        for (method, url), response in routes.items():
            if request.method == method and str(request.url).split("?")[0] == url:
                return response(request) if callable(response) else response
        return httpx.Response(404, json={"error": "unrouted", "url": str(request.url)})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def callback_request(app, query, session=None):
    request = Request(Request.create("/callback", query=query).scope | {"app": app})
    if session is not None:
        request.set_session(session)
    return request


def new_session():
    return Store("s", ArrayHandler(60))


def query_of(redirect):
    return {k: v[0] for k, v in parse_qs(urlparse(redirect.headers["location"]).query).items()}


@pytest.mark.parametrize("cls,authorize,scopes,separator", [
    (GitHubProvider, "https://github.com/login/oauth/authorize", "user:email", ","),
    (GoogleProvider, "https://accounts.google.com/o/oauth2/auth", "openid profile email", " "),
    (FacebookProvider, "https://www.facebook.com/v19.0/dialog/oauth", "email", ","),
    (GitLabProvider, "https://gitlab.com/oauth/authorize", "read_user", " "),
    (BitbucketProvider, "https://bitbucket.org/site/oauth2/authorize", "email", ","),
    (LinkedInProvider, "https://www.linkedin.com/oauth/v2/authorization", "openid profile email", " "),
    (SlackProvider, "https://slack.com/openid/connect/authorize", "openid profile email", " "),
    (XProvider, "https://twitter.com/i/oauth2/authorize", "users.read tweet.read", " "),
])
async def test_each_provider_redirects_with_state_and_its_scopes(app, cls, authorize, scopes, separator):
    from kitsune.http.context import reset_current_request, set_current_request

    session = new_session()
    request = callback_request(app, "", session)
    token = set_current_request(request)
    try:
        redirect = await cls(app, CONFIG).redirect()
    finally:
        reset_current_request(token)
    url = redirect.headers["location"]
    q = query_of(redirect)
    assert url.startswith(authorize + "?") and q["client_id"] == "cid" and q["redirect_uri"] == CONFIG["redirect"] and q["response_type"] == "code"
    assert q["scope"] == scopes.replace(" ", separator) and q["state"] == session.get(f"socialite.{cls.name}.state") and len(q["state"]) >= 30
    assert ("code_challenge" in q) == (cls is XProvider)


async def test_fluent_scopes_parameters_stateless_and_redirect_override(app):
    provider = GitHubProvider(app, CONFIG).with_scopes(["read:org", "user:email"]).with_({"allow_signup": "false"}).redirect_url("https://other.example.com/cb")
    redirect = await provider.stateless().redirect()
    q = query_of(redirect)
    assert q["scope"] == "user:email,read:org" and q["allow_signup"] == "false" and q["redirect_uri"] == "https://other.example.com/cb" and "state" not in q
    assert query_of(await GitHubProvider(app, CONFIG).stateless().set_scopes(["repo"]).redirect())["scope"] == "repo"
    with pytest.raises(RuntimeError, match="PKCE needs a session"):
        await GitHubProvider(app, CONFIG).stateless().with_pkce().redirect()
    with pytest.raises(RuntimeError, match="needs a session"):
        await GitHubProvider(app, CONFIG).redirect()
    for missing in ("client_id", "client_secret", "redirect"):
        with pytest.raises(ValueError, match=f"services.github.{missing}"):
            GitHubProvider(app, {k: v for k, v in CONFIG.items() if k != missing})


FIXTURES = {
    "github": (GitHubProvider, "https://github.com/login/oauth/access_token", "https://api.github.com/user",
               {"id": 7, "login": "octo", "name": "Octo Cat", "email": None, "avatar_url": "https://a/1.png"}, dict(id=7, nickname="octo", name="Octo Cat", email="octo@example.com", avatar="https://a/1.png")),
    "google": (GoogleProvider, "https://oauth2.googleapis.com/token", "https://www.googleapis.com/oauth2/v3/userinfo",
               {"sub": "g1", "name": "Gee", "email": "g@example.com", "picture": "https://p/g.png"}, dict(id="g1", nickname=None, name="Gee", email="g@example.com", avatar="https://p/g.png")),
    "facebook": (FacebookProvider, "https://graph.facebook.com/v19.0/oauth/access_token", "https://graph.facebook.com/v19.0/me",
                 {"id": "f1", "name": "Eff", "email": "f@example.com"}, dict(id="f1", nickname=None, name="Eff", email="f@example.com", avatar="https://graph.facebook.com/v19.0/f1/picture?width=1920")),
    "gitlab": (GitLabProvider, "https://gitlab.com/oauth/token", "https://gitlab.com/api/v4/user",
               {"id": 3, "username": "lab", "name": "Lab", "email": "l@example.com", "avatar_url": "https://a/l.png"}, dict(id=3, nickname="lab", name="Lab", email="l@example.com", avatar="https://a/l.png")),
    "bitbucket": (BitbucketProvider, "https://bitbucket.org/site/oauth2/access_token", "https://api.bitbucket.org/2.0/user",
                  {"uuid": "{b}", "username": "bb", "display_name": "Bit", "links": {"avatar": {"href": "https://a/b.png"}}}, dict(id="{b}", nickname="bb", name="Bit", email="bit@example.com", avatar="https://a/b.png")),
    "linkedin": (LinkedInProvider, "https://www.linkedin.com/oauth/v2/accessToken", "https://api.linkedin.com/v2/userinfo",
                 {"sub": "l1", "name": "Lin", "email": "lin@example.com", "picture": "https://p/l.png"}, dict(id="l1", nickname=None, name="Lin", email="lin@example.com", avatar="https://p/l.png")),
    "slack": (SlackProvider, "https://slack.com/api/openid.connect.token", "https://slack.com/api/openid.connect.userInfo",
              {"sub": "U1", "name": "Slacker", "email": "s@example.com", "picture": "https://p/s.png"}, dict(id="U1", nickname=None, name="Slacker", email="s@example.com", avatar="https://p/s.png")),
    "x": (XProvider, "https://api.twitter.com/2/oauth2/token", "https://api.twitter.com/2/users/me",
          {"data": {"id": "x1", "username": "ex", "name": "Ex", "profile_image_url": "https://p/x.png"}}, dict(id="x1", nickname="ex", name="Ex", email=None, avatar="https://p/x.png")),
}


@pytest.mark.parametrize("name", list(FIXTURES))
async def test_the_full_callback_exchanges_the_code_and_maps_the_user(app, name):
    cls, token_url, user_url, raw, expected = FIXTURES[name]
    seen = []
    routes = {("POST", token_url): httpx.Response(200, json={"access_token": "tok", "refresh_token": "ref", "expires_in": 3600, "scope": "a,b"}),
              ("GET", user_url): httpx.Response(200, json=raw),
              ("GET", "https://api.github.com/user/emails"): httpx.Response(200, json=[{"email": "x@example.com", "primary": False, "verified": True},
                                                                                         {"email": "octo@example.com", "primary": True, "verified": True}]),
              ("GET", "https://api.bitbucket.org/2.0/user/emails"): httpx.Response(200, json={"values": [{"email": "bit@example.com", "is_primary": True, "is_confirmed": True}]})}
    provider = cls(app, CONFIG, client_for(routes, seen))
    session = new_session()
    session.put(f"socialite.{provider.name}.state", "good-state")
    session.put(f"socialite.{provider.name}.verifier", "the-verifier")
    from kitsune.http.context import reset_current_request, set_current_request

    request = callback_request(app, "code=authcode&state=good-state", session)
    marker = set_current_request(request)
    try:
        user = await provider.user()
    finally:
        reset_current_request(marker)
    assert isinstance(user, SocialiteUser)
    for key, value in expected.items():
        assert getattr(user, key) == value, key
    assert user.token == "tok" and user.refresh_token == "ref" and user.expires_in == 3600 and user.approved_scopes == ["a", "b"] and user.get_raw() == raw
    assert (user.get_id(), user.get_email(), user.get_name(), user.get_nickname(), user.get_avatar()) == (expected["id"], expected["email"], expected["name"], expected["nickname"], expected["avatar"])
    exchange = seen[0]
    form = {k: v[0] for k, v in parse_qs(exchange.content.decode()).items()}
    assert form["grant_type"] == "authorization_code" and form["code"] == "authcode" and form["redirect_uri"] == CONFIG["redirect"]
    if cls.token_basic_auth:
        assert exchange.headers["authorization"] == "Basic " + base64.b64encode(b"cid:csecret").decode() and "client_secret" not in form
    else:
        assert form["client_id"] == "cid" and form["client_secret"] == "csecret"
    assert (form.get("code_verifier") == "the-verifier") == (cls is XProvider)
    assert session.get(f"socialite.{provider.name}.state") is None                                    # state is single use


async def test_facebook_signs_requests_with_an_app_secret_proof(app):
    import hmac

    seen = []
    provider = FacebookProvider(app, CONFIG, client_for({("GET", "https://graph.facebook.com/v19.0/me"): httpx.Response(200, json={"id": "1", "name": "N"})}, seen))
    await provider.user_from_token("tok")
    q = dict(seen[0].url.params)
    assert q["access_token"] == "tok" and q["fields"] == "name,email,gender,verified,link" and q["appsecret_proof"] == hmac.new(b"csecret", b"tok", hashlib.sha256).hexdigest()


async def test_github_email_fallbacks(app):
    def provider(emails):
        routes = {("GET", "https://api.github.com/user"): httpx.Response(200, json={"id": 1, "login": "o", "email": None}),
                  ("GET", "https://api.github.com/user/emails"): emails}
        return GitHubProvider(app, CONFIG, client_for(routes))

    assert (await provider(httpx.Response(200, json=[{"email": "p@example.com", "primary": True, "verified": False}])).user_from_token("t")).email == "p@example.com"
    assert (await provider(httpx.Response(200, json=[{"email": "n@example.com", "primary": False}])).user_from_token("t")).email is None
    assert (await provider(httpx.Response(403, json={})).user_from_token("t")).email is None
    narrow = GitHubProvider(app, CONFIG, client_for({("GET", "https://api.github.com/user"): httpx.Response(200, json={"id": 1, "email": "has@example.com"})})).set_scopes(["repo"])
    assert (await narrow.user_from_token("t")).email == "has@example.com"
    no_scope = GitHubProvider(app, CONFIG, client_for({("GET", "https://api.github.com/user"): httpx.Response(200, json={"id": 1, "email": None})})).set_scopes(["repo"])
    assert (await no_scope.user_from_token("t")).email is None
    bitbucket = BitbucketProvider(app, CONFIG, client_for({("GET", "https://api.bitbucket.org/2.0/user"): httpx.Response(200, json={"uuid": "u"}),
                                                           ("GET", "https://api.bitbucket.org/2.0/user/emails"): httpx.Response(500)}))
    assert (await bitbucket.user_from_token("t")).email is None


async def test_state_errors_provider_errors_and_failures(app):
    from kitsune.http.context import reset_current_request, set_current_request

    ok = {("POST", "https://github.com/login/oauth/access_token"): httpx.Response(200, json={"access_token": "t"}), ("GET", "https://api.github.com/user"): httpx.Response(200, json={"id": 1})}

    async def attempt(query, stored="good", routes=ok, stateless=False):
        provider = GitHubProvider(app, CONFIG, client_for(routes)).set_scopes([])
        session = new_session()
        if stored:
            session.put("socialite.github.state", stored)
        marker = set_current_request(callback_request(app, query, session))
        try:
            return await (provider.stateless() if stateless else provider).user()
        finally:
            reset_current_request(marker)

    for query in ("code=c&state=evil", "code=c", "code=c&state="):
        with pytest.raises(InvalidStateException):
            await attempt(query)
    with pytest.raises(InvalidStateException):
        await attempt("code=c&state=good", stored=None)
    assert (await attempt("code=c", stateless=True)).id == 1
    with pytest.raises(SocialiteException, match="access_denied"):
        await attempt("error=access_denied&state=good")
    with pytest.raises(SocialiteException, match="User said no"):
        await attempt("error=x&error_description=User+said+no&state=good")
    with pytest.raises(HttpException, match="did not send an authorisation code"):
        await attempt("state=good")
    bad_exchange = {**ok, ("POST", "https://github.com/login/oauth/access_token"): httpx.Response(200, json={"error": "bad_verification_code", "error_description": "The code passed is incorrect"})}
    with pytest.raises(SocialiteException, match="incorrect"):
        await attempt("code=c&state=good", routes=bad_exchange)
    with pytest.raises(SocialiteException, match="500"):
        await attempt("code=c&state=good", routes={**ok, ("POST", "https://github.com/login/oauth/access_token"): httpx.Response(500)})
    with pytest.raises(SocialiteException, match="could not fetch the user"):
        await attempt("code=c&state=good", routes={**ok, ("GET", "https://api.github.com/user"): httpx.Response(401)})
    with pytest.raises(RuntimeError, match="while handling a request"):
        await GitHubProvider(app, CONFIG, client_for(ok)).user()
    with pytest.raises(NotImplementedError):
        await Provider.map_user(GitHubProvider(app, CONFIG), {}, "t")


async def test_pkce_challenge_matches_the_stored_verifier(app):
    from kitsune.http.context import reset_current_request, set_current_request

    session = new_session()
    marker = set_current_request(callback_request(app, "", session))
    try:
        redirect = await XProvider(app, CONFIG).redirect()
    finally:
        reset_current_request(marker)
    verifier = session.get("socialite.x.verifier")
    assert query_of(redirect)["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() and query_of(redirect)["code_challenge_method"] == "S256"
    optional = GitHubProvider(app, CONFIG).with_pkce()
    marker = set_current_request(callback_request(app, "", new_session()))
    try:
        assert "code_challenge" in query_of(await optional.redirect())
    finally:
        reset_current_request(marker)


async def test_the_manager_builds_drivers_custom_providers_and_rejects_unknown_ones(app):
    app.make("config").set("services.github", CONFIG)
    app.make("config").set("services.twitter-oauth-2", CONFIG)
    manager = app.make("socialite")
    assert isinstance(manager, SocialiteManager) and isinstance(Socialite.driver("github"), GitHubProvider) and isinstance(manager.driver("twitter-oauth-2"), XProvider)
    with pytest.raises(ValueError, match="not supported"):
        manager.driver("myspace")
    with pytest.raises(ValueError, match="services.github.client_id"):
        app.make("config").set("services.github", {})
        manager.driver("github")

    class Acme(GitHubProvider):
        name = "acme"

    manager.extend("acme", lambda application, config: Acme(application, CONFIG))
    assert isinstance(manager.driver("acme"), Acme) and isinstance(manager.build_provider(GoogleProvider, CONFIG), GoogleProvider)
    manager.http_client = client_for({})
    app.make("config").set("services.github", CONFIG)
    assert manager.driver("github")._client is manager.http_client


async def test_sign_in_with_github_through_the_application(app, client):
    app.make("config").set("services.github", CONFIG)
    app.make("socialite").http_client = client_for({("POST", "https://github.com/login/oauth/access_token"): httpx.Response(200, json={"access_token": "gh-token"}),
                                                    ("GET", "https://api.github.com/user"): httpx.Response(200, json={"id": 99, "login": "octo", "name": "Octo", "email": "octo@example.com"})})
    Route.get("/auth/github", lambda: Socialite.driver("github").redirect()).middleware("web")
    Route.get("/auth/github/callback", lambda request: _callback(request)).middleware("web")
    start = await client.get("/auth/github")
    start.assert_redirect()
    state = query_of(start)["state"]
    done = await client.get_json("/auth/github/callback", params={"code": "abc", "state": state})
    done.assert_ok().assert_json({"id": 99, "email": "octo@example.com", "token": "gh-token"})
    (await client.get_json("/auth/github/callback", params={"code": "abc", "state": state})).assert_status(400)       # the state cannot be replayed
    (await client.get_json("/auth/github/callback", params={"code": "abc", "state": "forged"})).assert_status(400)


async def _callback(request):
    user = await Socialite.driver("github").user()
    return {"id": user.id, "email": user.email, "token": user.token}


async def test_default_http_client_over_a_real_socket_and_missing_pkce_verifier(app):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from kitsune.http.context import reset_current_request, set_current_request

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"access_token": "real"}')

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id": 5}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        class Local(GitHubProvider):
            token_url = base + "/token"
            user_url = base + "/user"

        provider = Local(app, CONFIG).set_scopes([]).stateless()
        marker = set_current_request(callback_request(app, "code=c"))
        try:
            assert (await provider.user()).token == "real"
        finally:
            reset_current_request(marker)

        class LocalX(XProvider):
            token_url = base + "/token"
            user_url = base + "/user"

            async def map_user(self, raw, token):
                return SocialiteUser(id=raw["id"])

        session = new_session()
        session.put("socialite.x.state", "s")                                                          # no verifier stored: the exchange simply omits it
        marker = set_current_request(callback_request(app, "code=c&state=s", session))
        try:
            assert (await LocalX(app, CONFIG).user()).id == 5
        finally:
            reset_current_request(marker)
    finally:
        server.shutdown()
