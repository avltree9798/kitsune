"""Gate, guards, hashing, the auth manager, auth middleware and the user provider, driven directly."""
import hashlib
import sys
import types

import pytest

from kitsune.auth.gate import Gate, GateResponse
from kitsune.auth.hashing import HashManager
from kitsune.auth.middleware import Authenticate, AuthenticateSession, Authorise, RedirectIfAuthenticated
from kitsune.auth.providers import ModelUserProvider
from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.exceptions import AuthenticationException, AuthorisationException
from kitsune.http.request import Request
from kitsune.session.store import ArrayHandler, Store
from app.models.post import Post
from app.models.user import User


def in_request(app, session=True, **kw):
    request = Request(Request.create("/x", **kw).scope | {"app": app})
    if session:
        request.set_session(Store("s", ArrayHandler(120)))
    return request, set_current_request(request)


# ---- Authenticatable ----------------------------------------------------------------------------------------------------------------------------
async def test_authenticatable_helpers(app, client):
    user = await User.create({"name": "A", "email": "a@example.com", "password": "hash"})
    assert user.get_auth_identifier_name() == "id" and user.get_auth_identifier() == user.id and user.get_auth_password() == "hash"
    app.make("gate").define("see", lambda u: u.name == "A")
    assert await user.can("see") and not await user.cannot("see") and await user.cannot("not-defined")


# ---- Gate ----------------------------------------------------------------------------------------------------------------------------------------------
async def test_gate_before_after_policies_and_guests(app, client):
    owner = await User.create({"name": "O", "email": "o@example.com", "password": "x"})
    other = await User.create({"name": "P", "email": "p@example.com", "password": "x"})
    post = await Post.create({"user_id": owner.id, "title": "T"})
    gate = app.make("gate")
    assert GateResponse.allow("ok").allowed and GateResponse.deny("no").message == "no" and not GateResponse.deny() and bool(GateResponse.allow())
    assert Gate.allow("m").allowed and not Gate.deny("m").allowed
    assert await gate.for_user(owner).allows("update", post) and not await gate.for_user(other).allows("update", post) and await gate.for_user(other).denies("update", post)
    assert not await gate.for_user(owner).allows("unknown-ability", post) and not await gate.for_user(owner).allows("anything")
    gate.define("flag", lambda user: True)
    gate.define("guest-ok", lambda user=None: True)
    assert not await gate.allows("flag") and await gate.allows("guest-ok") and gate.has("flag") and not gate.has("zzz")
    assert await gate.for_user(owner).check(["flag", "guest-ok"]) and not await gate.for_user(owner).check("flag unknown".split()) and await gate.for_user(owner).check("flag")
    assert await gate.for_user(owner).any(["nope", "flag"]) and not await gate.for_user(owner).any(["nope"]) and await gate.for_user(owner).none(["nope"])
    with pytest.raises(AuthorisationException, match="This action is unauthorised."):
        await gate.for_user(owner).authorise("nope")
    gate.define("rich", lambda user: GateResponse.deny("Not rich enough."))
    with pytest.raises(AuthorisationException, match="Not rich enough."):
        await gate.for_user(owner).authorise("rich")
    assert (await gate.for_user(owner).authorise("flag")).allowed

    seen = []
    gate.before(lambda user, ability, *args: True if ability == "superuser" else None)
    gate.after(lambda user, ability, result, args: seen.append((ability, result)) or (GateResponse.allow("overridden") if ability == "after-override" else None))
    assert await gate.for_user(owner).allows("superuser") and not await gate.for_user(owner).allows("plain-no") and await gate.for_user(owner).allows("after-override")
    assert ("plain-no", False) in seen and ("after-override", False) in seen and ("superuser", True) not in seen             # `before` short-circuits `after`


async def test_policy_hooks_registration_and_broken_policies(app, client, tmp_path, monkeypatch):
    owner = await User.create({"name": "O", "email": "o@example.com", "password": "x"})
    gate = app.make("gate")

    class Thing:
        pass

    class SubThing(Thing):
        pass

    class ThingPolicy:
        def before(self, user, ability):
            return True if ability == "always" else (False if ability == "never" else None)

        def view(self, user, thing):
            return True

        def create(self, user):
            return True

    gate.policy(Thing, ThingPolicy)
    assert await gate.for_user(owner).allows("always", Thing()) and not await gate.for_user(owner).allows("never", SubThing())
    assert await gate.for_user(owner).allows("view", SubThing()) and await gate.for_user(owner).allows("create", Thing) and not await gate.for_user(owner).allows("delete", Thing())

    package = tmp_path / "policies_pkg"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "widget_policy.py").write_text("import missing_dependency_xyz\n\n\nclass WidgetPolicy:\n    pass\n")
    (package / "gadget_policy.py").write_text("class WrongNamePolicy:\n    pass\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    app.make("config").set("auth.policies_package", "policies_pkg")

    class Widget:
        pass

    class Gadget:
        pass

    class Gizmo:
        pass

    for cls in (Gadget, Gizmo):
        assert not await gate.for_user(owner).allows("view", cls())                              # no policy found: denied, quietly
    with pytest.raises(ModuleNotFoundError, match="missing_dependency_xyz"):
        await gate.for_user(owner).allows("view", Widget())                                      # a policy whose own import is broken is surfaced
    app.make("config").set("auth.policies_package", "no_such_package.policies")
    assert not await Gate(app).for_user(owner).allows("view", Gizmo())


async def test_gate_without_a_logged_in_user_uses_the_guard(app, client):
    gate = app.make("gate")
    gate.define("who", lambda user: user is not None and user.name == "Guard")
    assert not await gate.allows("who")
    user = await User.create({"name": "Guard", "email": "g@example.com", "password": "x"})
    client.acting_as(user)
    assert await gate.allows("who")


# ---- guards ---------------------------------------------------------------------------------------------------------------------------------------------
async def test_guard_state_outside_and_inside_a_request(app, client):
    user = await User.create({"name": "A", "email": "a@example.com", "password": "x"})
    guard = app.make("auth").guard("api")
    assert guard.cached_user() is None and not guard.has_user()
    guard.set_user(user)
    assert guard.has_user() and await guard.check() and not await guard.guest() and await guard.id() == user.id and guard.cached_user() is None
    guard.set_user(None)
    request, token = in_request(app)
    try:
        assert await guard.user() is None and await guard.id() is None and guard.cached_user(request) is None
        guard.set_user(user)
        assert guard.cached_user(request) is user and guard.cached_user() is user
    finally:
        reset_current_request(token)
    with pytest.raises(NotImplementedError):
        from kitsune.auth.guards import Guard

        await Guard("g", None, None)._resolve_user()


async def test_token_guard_reads_bearer_query_and_form_tokens(app, client):
    user = await User.create({"name": "T", "email": "t@example.com", "password": "x", "api_token": "tok-123"})
    guard = app.make("auth").guard("api")
    for kwargs in ({"headers": {"authorization": "Bearer tok-123"}}, {"query": "api_token=tok-123"}):
        request, token = in_request(app, session=False, **kwargs)
        try:
            guard._state().clear()
            assert (await guard.user()).id == user.id
        finally:
            reset_current_request(token)
    request, token = in_request(app, session=False, method="POST", headers={"content-type": "application/x-www-form-urlencoded"})
    request._input = {"api_token": "tok-123"}
    try:
        guard._state().clear()
        assert (await guard.user()).id == user.id
    finally:
        reset_current_request(token)
    for none in ({}, {"headers": {"authorization": "Bearer wrong"}}):
        request, token = in_request(app, session=False, **none)
        try:
            guard._state().clear()
            assert await guard.user() is None
        finally:
            reset_current_request(token)
    guard._state().clear()
    assert await guard.user() is None                                                              # no request at all
    app.make("auth").acting_as(user, "api")
    assert await guard.user() is user
    await guard.logout()
    assert await guard.user() is None                                                              # logging out also ends an acting_as session


async def test_request_and_custom_guards_and_manager_errors(app, client):
    manager = app.make("auth")
    user = await User.create({"name": "R", "email": "r@example.com", "password": "x"})
    manager.via_request("header-user", lambda request: user if request is not None and request.headers.get("x-user") == "yes" else None)

    async def async_callback(request):
        return user

    manager.via_request("async-user", async_callback)
    manager.app.make("config").set("auth.guards.hdr", {"driver": "header-user", "provider": "users"})
    manager.app.make("config").set("auth.guards.asy", {"driver": "async-user", "provider": "users"})
    manager.app.make("config").set("auth.guards.cust", {"driver": "custom-driver", "provider": "users"})
    manager.app.make("config").set("auth.guards.odd", {"driver": "mystery", "provider": "users"})
    manager.app.make("config").set("auth.guards.noprov", {"driver": "session", "provider": "ghost"})
    request, token = in_request(app, headers={"x-user": "yes"})
    try:
        hdr = manager.guard("hdr")
        assert (await hdr.user()).id == user.id
        await hdr.logout()
        assert await hdr.user() is None
        asy = manager.guard("asy")
        assert (await asy.user()).id == user.id
        await asy.logout()
    finally:
        reset_current_request(token)
    sentinel = object()
    manager.extend("custom-driver", lambda name, provider, mgr, cfg: sentinel)
    assert manager.guard("cust") is sentinel
    with pytest.raises(ValueError, match="Auth driver \\[mystery\\]"):
        manager.guard("odd")
    with pytest.raises(KeyError, match="Auth guard \\[nope\\] is not defined"):
        manager.guard("nope")
    with pytest.raises(KeyError, match="Auth provider \\[ghost\\] is not defined"):
        manager.guard("noprov")
    with pytest.raises(AttributeError):
        manager._private_thing
    request, token = in_request(app)
    try:
        manager.should_use("api")
        assert manager.default_guard_name() == "api"
    finally:
        reset_current_request(token)
    manager.should_use("api")                                                                      # outside a request: ignored
    assert manager.default_guard_name() == "web"


async def test_session_guard_login_remember_logout_and_password_helpers(app, client):
    user = await User.create({"name": "S", "email": "s@example.com", "password": app.make("hash").make("secret")})
    manager = app.make("auth")
    guard = manager.guard("web")
    with pytest.raises(RuntimeError, match="needs a session"):
        guard._session()
    assert not await guard.attempt({"email": "s@example.com", "password": "nope"}) and not await guard.attempt({"email": "ghost@example.com", "password": "secret"})
    request, token = in_request(app)
    try:
        assert await guard.once({"email": "s@example.com", "password": "secret"}) is True and guard._state().get("user") is None
        assert await guard.validate({"email": "s@example.com", "password": "secret"}) and not await guard.validate({"email": "s@example.com", "password": "x"})
        assert await guard.attempt({"email": "s@example.com", "password": "secret"}, remember=True) and (await guard.user()).id == user.id
        assert request.session.get(guard.session_key) == user.id and (await User.find(user.id)).remember_token
        assert not await manager.confirm_password("wrong") and await manager.confirm_password("secret") and request.session.get("auth.password_confirmed_at")
        assert not await manager.logout_other_devices("wrong")
        before = request.session.get("password_hash_web")
        assert await manager.logout_other_devices("secret") and request.session.get("password_hash_web") != before
        assert (await guard.login_using_id(user.id)).id == user.id and await guard.login_using_id(99999) is None
    finally:
        reset_current_request(token)
    request, token = in_request(app, headers={"cookie": f"remember_web=whatever"})
    try:
        guard._state().clear()
        await guard.login(await User.find(user.id), remember=False)
        await guard.logout()
        assert await guard.user() is None and request.session.get(guard.session_key) is None
    finally:
        reset_current_request(token)
    guard._state().clear()
    await guard.logout()                                                                           # logging out with no request is harmless
    assert await manager.confirm_password("secret") is False and await manager.logout_other_devices("secret") is False


async def test_middleware_authenticate_guest_authorise_and_session_invalidation(app, client):
    user = await User.create({"name": "M", "email": "m@example.com", "password": app.make("hash").make("secret")})
    post = await Post.create({"user_id": user.id, "title": "Mine"})

    async def ok(request):
        return "passed"

    auth, guest = Authenticate(app), RedirectIfAuthenticated(app)
    request, token = in_request(app)
    try:
        with pytest.raises(AuthenticationException):
            await auth.handle(request, ok)
        assert await guest.handle(request, ok) == "passed"
        app.make("auth").acting_as(user)
        assert await auth.handle(request, ok) == "passed" and (await guest.handle(request, ok)).status_code == 302
        assert await auth.handle(request, ok, "web", "api") == "passed"
    finally:
        reset_current_request(token)
        app.make("auth")._acting_as.clear()

    router = app.make("router")
    route = next(r for r in router.routes if r.uri == "/api/posts/{post}") if any(r.uri == "/api/posts/{post}" for r in router.routes) else None
    authorise = Authorise(app)
    app.make("gate").define("see", lambda u, p: True)
    request, token = in_request(app)
    try:
        client.acting_as(user)
        request._bound["post"] = post
        request._prepared = None
        assert await authorise.handle(request, ok, "see", "post") == "passed"
        request._bound.clear()
        request._route_params = {"post": "raw-value"}
        app.make("gate").define("see-raw", lambda u, p: p == "raw-value")
        assert await authorise.handle(request, ok, "see-raw", "post") == "passed"
        app.make("gate").define("see-class", lambda u, p: p is Post)
        assert await authorise.handle(request, ok, "see-class", "app.models.post.Post") == "passed"
        with pytest.raises(AuthorisationException):
            await authorise.handle(request, ok, "never-defined", "post")
    finally:
        reset_current_request(token)
        app.make("auth")._acting_as.clear()

    sessions = AuthenticateSession(app)
    guard = app.make("auth").guard("web")
    request, token = in_request(app)
    try:
        assert await sessions.handle(request, ok) == "passed"                                    # nobody logged in
        await guard.login(user)
        request.session.forget(f"password_hash_{guard.name}")
        assert await sessions.handle(request, ok) == "passed" and request.session.get("password_hash_web")      # first sight: remembered
        assert await sessions.handle(request, ok) == "passed"                                    # unchanged: fine
        user.password = app.make("hash").make("changed")
        await user.save()
        guard.set_user(await User.find(user.id))
        with pytest.raises(AuthenticationException):
            await sessions.handle(request, ok)                                                    # password changed elsewhere: this session ends
        assert request.session.get(guard.session_key) is None
    finally:
        reset_current_request(token)


def configured(app, hashing):
    class Holder:
        def make(self, name):
            return types.SimpleNamespace(get=lambda key, default=None: hashing)

    return Holder()


# ---- hashing --------------------------------------------------------------------------------------------------------------------------------------------
def test_hash_manager_drivers_info_check_and_rehash(app):
    scrypt = HashManager(configured(app, {"driver": "scrypt", "scrypt": {"n": 1024, "r": 8, "p": 1}}))
    h = scrypt.make("pw")
    assert scrypt.check("pw", h) and not scrypt.check("other", h) and scrypt.info(h)["algo"] == "scrypt" and not scrypt.needs_rehash(h)
    assert scrypt.needs_rehash(h, n=2048) and scrypt.needs_rehash(scrypt.make("pw", n=2048)) is True
    pb = HashManager(configured(app, {"driver": "pbkdf2"}))
    p = pb.make("pw", rounds=1000)
    assert pb.check("pw", p) and pb.info(p)["algo"] == "pbkdf2-sha256" and not pb.needs_rehash(p) and scrypt.needs_rehash(p) and pb.needs_rehash(h)
    assert scrypt.make("pw", driver="pbkdf2", rounds=1000).startswith("$pbkdf2-sha256$i=1000$")
    with pytest.raises(ValueError, match="Unsupported hash driver"):
        scrypt.make("pw", driver="rot13")
    assert scrypt.info("garbage") == {"algo": None, "options": {}}
    for bad in (None, "", "garbage", "$unknown$a=1$AA$AA", "$scrypt$ln=zz,r=8,p=1$AA$AA", "$scrypt$ln=10$AA$AA", "$pbkdf2-sha256$i=x$AA$AA"):
        assert scrypt.check("pw", bad) is False
    assert scrypt.check("", scrypt.make("")) is True


# ---- the user provider ----------------------------------------------------------------------------------------------------------------------------------
async def test_model_user_provider_edges(app, client):
    with pytest.raises(RuntimeError, match="No user model configured"):
        ModelUserProvider(app, {}).model
    assert ModelUserProvider(app, {"model": User}).model is User
    provider = ModelUserProvider(app, {"model": "app.models.user.User"})
    user = await User.create({"name": "P", "email": "p@example.com", "password": "x"})
    assert (await provider.retrieve_by_id(str(user.id))).id == user.id and await provider.retrieve_by_id("not-a-number") is None and await provider.retrieve_by_id(99999) is None
    assert await provider.retrieve_by_credentials({"password": "only"}) is None and (await provider.retrieve_by_credentials({"email": "p@example.com", "password": "x"})).id == user.id
    assert (await provider.retrieve_by_credentials({"email": ["p@example.com", "zz"]})).id == user.id
    assert await provider.validate_credentials(None, {"password": "x"}) is False and await provider.validate_credentials(None, {}) is False
    user.api_token = hashlib.sha256(b"plain").hexdigest()
    await user.save()
    assert (await provider.retrieve_by_token("api_token", "plain", hashed=True)).id == user.id and await provider.retrieve_by_token("api_token", "plain") is None
