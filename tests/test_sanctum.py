"""Personal access tokens (hashed, abilities, expiry), the sanctum guard, ability middleware, SPA cookie auth and pruning."""
import datetime as dt
import io

import pytest

from kitsune.auth.sanctum import PersonalAccessToken
from kitsune.console.command import Output
from kitsune.facades import Route
from app.models.user import User


@pytest.fixture
async def ann(client):
    return await User.create({"name": "Ann", "email": "ann@example.com", "password": "x"})


@pytest.fixture(autouse=True)
def routes(app):
    Route.get("/whoami", lambda request: _whoami(request)).middleware("auth:sanctum")
    Route.get("/read-only", lambda: {"ok": True}).middleware("auth:sanctum", "abilities:read")
    Route.get("/both", lambda: {"ok": True}).middleware("auth:sanctum", "abilities:read,write")
    Route.get("/either", lambda: {"ok": True}).middleware("auth:sanctum", "ability:read,write")
    Route.get("/unauthenticated-abilities", lambda: {"ok": True}).middleware("abilities:read")
    Route.get("/guest-ability", lambda: {"ok": True}).middleware("ability:read")


async def _whoami(request):
    user = await request.user()
    return {"id": user.id, "token": user.current_access_token().name, "can_read": user.token_can("read"), "cant_write": user.token_cant("write")}


async def test_tokens_are_created_hashed_and_listed(ann):
    result = await ann.create_token("laptop", ["read"])
    plain = result.plain_text_token
    assert plain.startswith(f"{result.access_token.id}|") and len(plain.split("|")[1]) == 40
    stored = await PersonalAccessToken.find(result.access_token.id)
    assert stored.token != plain.split("|")[1] and stored.token == PersonalAccessToken.hash(plain.split("|")[1]) and plain not in repr(stored.to_dict())
    assert stored.ability_list == ["read"] and stored.can("read") and stored.cant("write") and stored.tokenable_type.endswith("models.user:User")
    wildcard = await ann.create_token("all")
    assert (await PersonalAccessToken.find(wildcard.access_token.id)).can("anything")
    assert len(await ann.tokens().get()) == 2 and (await ann.tokens().where("name", "laptop").first()).id == stored.id
    assert ann.current_access_token() is None and ann.token_cant("read") and not ann.token_can("read")


async def test_bearer_tokens_authenticate_and_expose_their_abilities(client, ann):
    token = (await ann.create_token("cli", ["read"])).plain_text_token
    (await client.get_json("/whoami")).assert_unauthorised()
    client.with_token(token)
    (await client.get_json("/whoami")).assert_ok().assert_json({"id": ann.id, "token": "cli", "can_read": True, "cant_write": True})
    first = (await PersonalAccessToken.find(int(token.split("|")[0]))).last_used_at
    assert first is not None
    (await client.get_json("/whoami")).assert_ok()                                                      # within a minute: no second write
    assert (await PersonalAccessToken.find(int(token.split("|")[0]))).last_used_at == first


async def test_forged_malformed_and_foreign_tokens_are_rejected(client, ann):
    good = (await ann.create_token("cli")).plain_text_token
    token_id, secret = good.split("|")
    for bad in (f"{token_id}|{'x' * 40}", f"{int(token_id) + 99}|{secret}", f"abc|{secret}", "|", "", f"{token_id}|"):
        client.with_header("Authorization", f"Bearer {bad}")
        (await client.get_json("/whoami")).assert_unauthorised()
    client.with_token(good)
    (await client.get_json("/whoami")).assert_ok()
    token = await PersonalAccessToken.find(int(token_id))
    token.tokenable_type = "other.module:Thing"
    await token.save()
    (await client.get_json("/whoami")).assert_unauthorised()
    token.tokenable_type = "app.models.user:User"
    token.tokenable_id = "99999"
    await token.save()
    (await client.get_json("/whoami")).assert_unauthorised()                                           # the owner no longer exists


async def test_a_bare_secret_matches_by_hash(client, ann):
    result = await ann.create_token("bare")
    secret = result.plain_text_token.split("|")[1]
    assert (await PersonalAccessToken.find_token(secret)).id == result.access_token.id and await PersonalAccessToken.find_token("nope") is None


async def test_expiry_by_timestamp_and_by_global_setting(app, client, ann):
    expired = await ann.create_token("old", expires_at=dt.datetime.now() - dt.timedelta(minutes=1))
    client.with_token(expired.plain_text_token)
    (await client.get_json("/whoami")).assert_unauthorised()
    fresh = await ann.create_token("fresh", expires_at=dt.datetime.now() + dt.timedelta(hours=1))
    client.with_token(fresh.plain_text_token)
    (await client.get_json("/whoami")).assert_ok()
    app.make("config").set("sanctum.expiration", 60)
    stale = await ann.create_token("stale")
    row = await PersonalAccessToken.find(stale.access_token.id)
    row.created_at = dt.datetime.now() - dt.timedelta(minutes=61)
    await row.save()
    client.with_token(stale.plain_text_token)
    (await client.get_json("/whoami")).assert_unauthorised()
    assert (await PersonalAccessToken.find(fresh.access_token.id)).expired() is False and row.expired(60) is True and row.expired() is False


async def test_ability_middleware(client, ann):
    reader = (await ann.create_token("r", ["read"])).plain_text_token
    writer = (await ann.create_token("w", ["write"])).plain_text_token
    everything = (await ann.create_token("a")).plain_text_token
    client.with_token(reader)
    (await client.get_json("/read-only")).assert_ok()
    (await client.get_json("/both")).assert_forbidden()
    (await client.get_json("/either")).assert_ok()
    client.with_token(writer)
    (await client.get_json("/read-only")).assert_forbidden().assert_json({"message": "Invalid ability provided."})
    (await client.get_json("/either")).assert_ok()
    client.with_token(everything)
    for path in ("/read-only", "/both", "/either"):
        (await client.get_json(path)).assert_ok()
    client.with_token("")
    (await client.get_json("/unauthenticated-abilities")).assert_unauthorised()
    (await client.get_json("/guest-ability")).assert_unauthorised()
    client.acting_as(ann, "web")
    (await client.get_json("/unauthenticated-abilities")).assert_unauthorised()                       # a session user has no token, so no abilities


async def test_spa_cookie_authentication_for_stateful_origins(app, client, ann):
    Route.get("/spa-user", lambda request: _spa(request)).middleware("web", "auth:sanctum")
    (await client.get("/sanctum/csrf-cookie")).assert_status(204)
    assert client.cookie("XSRF-TOKEN")
    (await client.get_json("/spa-user", headers={"Origin": "http://localhost:8000"})).assert_unauthorised()          # stateful, but nobody is logged in
    client.acting_as(ann, "web")
    (await client.get_json("/spa-user", headers={"Origin": "http://localhost:8000"})).assert_ok().assert_json({"id": ann.id, "token": None})
    (await client.get_json("/spa-user", headers={"Referer": "http://127.0.0.1/page"})).assert_ok()                  # the Referer counts when there is no Origin
    (await client.get_json("/spa-user", headers={"Origin": "https://evil.example"})).assert_unauthorised()          # a foreign origin never gets cookie auth
    (await client.get_json("/spa-user")).assert_unauthorised()                                                      # neither does a request with no origin at all
    (await client.get_json("/read-only", headers={"Origin": "http://localhost:8000"})).assert_unauthorised()        # cookie users carry no token, so no token abilities


async def _spa(request):
    user = await request.user()
    return {"id": user.id, "token": user.current_access_token()}


async def test_logging_out_deletes_the_current_token(app, client, ann):
    result = await ann.create_token("session")
    client.with_token(result.plain_text_token)
    Route.post("/logout-token", lambda request: _logout(request)).middleware("auth:sanctum")
    (await client.post_json("/logout-token")).assert_ok()
    assert await PersonalAccessToken.find(result.access_token.id) is None
    (await client.get_json("/whoami")).assert_unauthorised()


async def _logout(request):
    await request.app.make("auth").guard("sanctum").logout()
    return {"ok": True}


async def test_token_prefix_and_pruning(app, client, ann):
    app.make("config").set("sanctum.token_prefix", "kit_")
    result = await ann.create_token("prefixed")
    assert result.plain_text_token.startswith("kit_")
    client.with_token(result.plain_text_token)
    (await client.get_json("/whoami")).assert_ok()
    app.make("config").set("sanctum.token_prefix", "")
    old = await ann.create_token("gone", expires_at=dt.datetime.now() - dt.timedelta(hours=48))
    recent = await ann.create_token("recent", expires_at=dt.datetime.now() - dt.timedelta(hours=1))
    app.make("config").set("sanctum.expiration", 60)
    ancient = await ann.create_token("ancient")
    row = await PersonalAccessToken.find(ancient.access_token.id)
    row.created_at = dt.datetime.now() - dt.timedelta(hours=30)
    await row.save()
    out = Output(io.StringIO(), colour=False)
    assert await app.make("console").run(["sanctum:prune-expired"], out) == 0 and "2 token(s) pruned" in out.stream.getvalue()
    assert await PersonalAccessToken.find(old.access_token.id) is None and await PersonalAccessToken.find(ancient.access_token.id) is None
    assert await PersonalAccessToken.find(recent.access_token.id) is not None
    out = Output(io.StringIO(), colour=False)
    await app.make("console").run(["sanctum:prune-expired", "--hours=0"], out)
    assert "1 token(s) pruned" in out.stream.getvalue()                                               # `recent` expired an hour ago


async def test_the_guard_works_outside_a_request_and_migrations_can_be_skipped(app, client, ann, tmp_path):
    from kitsune.auth.sanctum import SanctumServiceProvider
    from kitsune.foundation import Application

    assert await app.make("auth").guard("sanctum").user() is None
    quiet = Application.configure(tmp_path / "quiet").with_config({"session.driver": "array", "sanctum.migrations": False}).create()
    assert quiet.migration_paths == []
    optout = Application.configure(tmp_path / "optout").with_config({"session.driver": "array"})
    SanctumServiceProvider.ignore_migrations = True
    try:
        built = optout.create()
        built.register(SanctumServiceProvider)
        assert built.migration_paths == []
    finally:
        SanctumServiceProvider.ignore_migrations = False


async def test_application_settings_win_over_provider_defaults(tmp_path):
    from kitsune.foundation import Application

    app = Application.configure(tmp_path / "custom").with_config({
        "session.driver": "array", "sanctum.stateful": ["spa.example.com"], "sanctum.guard": ["api"], "sanctum.expiration": 5, "sanctum.token_prefix": "x_",
        "auth.guards.sanctum": {"driver": "sanctum", "provider": "users"}}).create()
    app.register("kitsune.auth.sanctum.SanctumServiceProvider")
    config = app.make("config")
    assert config.get("sanctum.stateful") == ["spa.example.com"] and config.get("sanctum.guard") == ["api"] and config.get("sanctum.expiration") == 5 and config.get("sanctum.token_prefix") == "x_"


async def test_pruning_without_a_global_expiration_and_lazy_last_used_updates(app, client, ann):
    out = Output(io.StringIO(), colour=False)
    await ann.create_token("expired", expires_at=dt.datetime.now() - dt.timedelta(days=3))
    assert await app.make("console").run(["sanctum:prune-expired"], out) == 0 and "1 token(s) pruned" in out.stream.getvalue()
    result = await ann.create_token("touch")
    row = await PersonalAccessToken.find(result.access_token.id)
    row.last_used_at = dt.datetime.now() - dt.timedelta(minutes=5)
    await row.save()
    client.with_token(result.plain_text_token)
    (await client.get_json("/whoami")).assert_ok()
    assert (dt.datetime.now() - (await PersonalAccessToken.find(row.id)).last_used_at).total_seconds() < 60


async def test_tokens_for_models_without_the_mixin_still_authenticate(app, client, ann):
    import types

    from kitsune.auth.sanctum import SanctumGuard
    from kitsune.http.context import reset_current_request, set_current_request
    from kitsune.http.request import Request

    token = (await ann.create_token("plain")).plain_text_token
    request = Request(Request.create("/x", headers={"authorization": f"Bearer {token}"}).scope | {"app": app})

    class Provider:
        model = User

        async def retrieve_by_id(self, identifier):
            return types.SimpleNamespace(id=identifier)

    guard = SanctumGuard("s", Provider(), app.make("auth"), {}, app)
    marker = set_current_request(request)
    try:
        assert (await guard.user()).id == str(ann.id)
        guard._state().clear()
        request.headers.__dict__["_list"] = []
        assert await guard.user() is None
        stateful = Request(Request.create("/x", headers={"origin": "http://localhost:8000"}).scope | {"app": app})
        reset_current_request(marker)
        marker = set_current_request(stateful)
        guard._state().clear()
        assert await guard.user() is None                                                              # stateful origin but no session: falls through to (absent) bearer token
    finally:
        reset_current_request(marker)


async def test_any_ability_rejects_tokens_with_none_of_them_and_logout_without_a_token(app, client, ann):
    unrelated = (await ann.create_token("o", ["other"])).plain_text_token
    client.with_token(unrelated)
    (await client.get_json("/either")).assert_forbidden()
    client.with_token("")
    client.acting_as(ann, "sanctum")
    await app.make("auth").guard("sanctum").logout()                                                   # nothing to revoke when the user came from a session
    assert await app.make("auth").guard("sanctum").user() is None
