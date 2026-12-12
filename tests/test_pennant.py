"""Feature flags: definitions, scopes, stored values, rich values, bulk operations, stores, middleware and the purge command."""
import io

import pytest

from kitsune.console.command import Output
from kitsune.facades import Feature, Route
from kitsune.pennant import EVERYONE, NULL_SCOPE, ArrayStore, DatabaseStore, FeatureManager, scope_key
from app.models.user import User


@pytest.fixture(params=["array", "database"])
async def features(request, app, client):
    app.make("config").set("pennant.stores.database", {"driver": "database"})
    manager = app.make("feature")
    manager._definitions.clear()
    manager._stores.clear()
    manager.flush_cache()
    manager.use_store(request.param)
    return manager


@pytest.fixture
async def users(client):
    return await User.create({"name": "Ann", "email": "ann@example.com", "password": "x"}), await User.create({"name": "Bo", "email": "bo@example.com", "password": "x"})


async def test_scope_keys():
    class WithIdentifier:
        def to_feature_identifier(self):
            return "team:7"

    class Keyed:
        def get_key(self):
            return 5

    assert scope_key(None) == NULL_SCOPE and scope_key("abc") == "abc" and scope_key(3) == "3" and scope_key(WithIdentifier()) == "team:7" and scope_key(Keyed()).endswith("Keyed|5")
    with pytest.raises(TypeError, match="to_feature_identifier"):
        scope_key(object())


async def test_features_resolve_per_scope_and_remember_the_answer(features, users):
    ann, bo = users
    calls = []
    features.define("beta", lambda user: calls.append(user.name) or user.name == "Ann")
    assert await features.for_(ann).active("beta") is True and await features.for_(bo).active("beta") is False
    assert await features.for_(ann).active("beta") and await features.for_(ann).inactive("nope") and calls == ["Ann", "Bo"]        # resolved once per scope
    features.flush_cache()
    assert await features.for_(ann).active("beta") and calls == ["Ann", "Bo"]                                                     # and remembered by the store
    assert await features.for_(bo).inactive("beta") and await features.for_(ann).inactive("undefined-feature") is True
    assert await features.for_(ann).value("beta") is True and await features.for_(ann, bo).active("beta") is False and await features.for_(ann, bo).inactive("beta") is False


async def test_default_scope_is_the_logged_in_user_and_can_be_replaced(features, users, client):
    ann, bo = users
    features.define("beta", lambda user: user is not None and user.name == "Ann")
    assert await features.active("beta") is False                                                                                   # a guest
    features.flush_cache()
    client.acting_as(ann)
    assert await features.active("beta") is True and await Feature.active("beta") is True
    features.resolve_scope_using(lambda: bo)
    assert await features.active("beta") is False
    async def async_scope():
        return ann

    features.resolve_scope_using(async_scope)
    assert await features.active("beta") is True


async def test_rich_values_bulk_operations_and_conditionals(features, users):
    ann, bo = users
    features.define("plan", lambda user: "pro" if user.name == "Ann" else False)
    features.define("limit", lambda user: 10)
    features.define("constant", True)
    features.define("no-scope", lambda: "ignored the scope")
    pending = features.for_(ann)
    assert await pending.value("plan") == "pro" and await pending.values(["plan", "limit"]) == {"plan": "pro", "limit": 10} and await features.for_(bo).value("plan") is False
    assert await pending.all() == {"constant": True, "limit": 10, "no-scope": "ignored the scope", "plan": "pro"} and await pending.load() == await pending.all() and await pending.load("limit") == {"limit": 10}
    assert await pending.active("plan", "limit") and await pending.all_are_active(["plan", "limit"]) and await pending.some_are_active(["plan", "nope"]) and not await pending.all_are_active("plan", "nope")
    assert await features.for_(bo).all_are_inactive(["plan", "nope"]) and await features.for_(bo).some_are_inactive(["plan", "limit"]) and not await pending.some_are_inactive(["plan", "limit"])
    assert await pending.when("plan", lambda value: f"on:{value}", lambda: "off") == "on:pro" and await features.for_(bo).when("plan", lambda v: "on", lambda: "off") == "off"
    assert await features.for_(bo).when("plan", lambda v: "on") is None
    async def async_on(value):
        return "async-on"

    assert await pending.when("plan", async_on) == "async-on" and await features.for_(bo).unless("plan", lambda: "was off") == "was off" and await pending.unless("plan", lambda: "x", lambda v: f"on:{v}") == "on:pro"
    assert await features.for_(bo).unless("limit", lambda: "x") is None
    assert features.defined() == ["constant", "limit", "no-scope", "plan"] and pending.defined() == features.defined()


async def test_manual_activation_deactivation_forgetting_and_everyone(features, users):
    ann, bo = users
    features.define("beta", lambda user: False)
    await features.for_(ann).activate("beta")
    assert await features.for_(ann).active("beta") and await features.for_(bo).inactive("beta")
    await features.for_(ann).deactivate(["beta"])
    assert await features.for_(ann).inactive("beta")
    await features.for_(ann).activate("beta", "variant-b")
    assert await features.for_(ann).value("beta") == "variant-b"
    await features.for_(ann).forget("beta")
    assert await features.for_(ann).inactive("beta")                                                                               # back to the resolver's answer
    await features.for_everyone().activate("beta", "everyone")
    assert await features.for_(bo).value("beta") == "everyone" and await features.for_(ann).value("beta") == "everyone"
    await features.for_(bo).deactivate("beta")
    assert await features.for_(bo).inactive("beta") and await features.for_(ann).active("beta")                                    # a scope-specific value beats the global one
    await features.for_everyone().forget("beta")
    assert await features.for_(ann).inactive("beta")
    await features.for_everyone().activate("beta")
    assert await features.for_(ann).active("beta")
    await features.for_(ann, bo).activate("beta")
    assert await features.for_(ann, bo).active("beta")


async def test_class_based_features_names_and_purging(features, users):
    ann, bo = users

    class NewCheckout:
        def resolve(self, scope):
            return scope.name == "Ann"

    class Named:
        name = "custom-name"

        async def resolve(self, scope):
            return "async-value"

    features.define(NewCheckout)
    features.define(Named())
    assert features.defined() == ["custom-name", "new-checkout"]
    assert await features.for_(ann).active("new-checkout") and await features.for_(ann).value("custom-name") == "async-value"
    await features.for_(bo).active("new-checkout")
    await features.purge("new-checkout")
    features._definitions["new-checkout"] = lambda scope: "changed"
    assert await features.for_(ann).value("new-checkout") == "changed" and await features.for_(ann).value("custom-name") == "async-value"
    await features.for_(ann).purge()
    features._definitions["custom-name"] = lambda scope: "again"
    assert await features.for_(ann).value("custom-name") == "again"


async def test_the_feature_middleware_and_purge_command(app, client, features, users):
    ann, _ = users
    features.define("beta", lambda user: user is not None and user.name == "Ann")
    features.define("alpha", True)
    Route.get("/beta", lambda: {"ok": True}).middleware("features:beta")
    Route.get("/both", lambda: {"ok": True}).middleware("features:beta,alpha")
    (await client.get_json("/beta")).assert_status(400).assert_json({"message": "Feature is not active."})
    client.acting_as(ann)
    features.flush_cache()
    (await client.get_json("/beta")).assert_ok()
    (await client.get_json("/both")).assert_ok()

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    code, text = await run("pennant:purge", "beta")
    assert code == 0 and "Purged beta" in text
    code, text = await run("pennant:purge", "--except=alpha")
    assert "Purged beta" in text and "alpha" not in text.replace("Purged beta successfully.", "")
    code, text = await run("pennant:purge")
    assert "Purged all features successfully." in text


async def test_stores_directly_and_configuration(app, client):
    store = ArrayStore()
    await store.set("a", "s", {"x": 1})
    await store.set("b", "s", 2)
    assert await store.get("a", "s") == (True, {"x": 1}) and await store.get("a", "other") == (False, None)
    await store.delete("a", "s")
    await store.delete("a", "s")
    await store.purge(["b"])
    await store.set("c", "s", 3)
    await store.purge(None)
    assert store.items == {}
    database = DatabaseStore(app)
    await database.set("a", "s", [1])
    await database.set("a", "s", [2])
    assert await database.get("a", "s") == (True, [2]) and await database.get("a", "t") == (False, None)
    await database.set("b", "s", True)
    await database.purge(["a"])
    assert await database.get("a", "s") == (False, None) and (await database.get("b", "s"))[0]
    await database.purge(None)
    assert await database.get("b", "s") == (False, None)
    manager = FeatureManager(app)
    app.make("config").set("pennant.stores.shared", {"driver": "carrier-pigeon"})
    with pytest.raises(ValueError, match="not defined"):
        manager.store("shared")
    with pytest.raises(AttributeError):
        manager.nonsense
    with pytest.raises(AttributeError):
        manager._private
    assert app.make("feature").store() is app.make("feature").store() and isinstance(app.make("feature").store("array"), ArrayStore)
    assert EVERYONE != NULL_SCOPE


async def test_builtin_resolvers_and_provider_options(tmp_path):
    from kitsune.foundation import Application
    from kitsune.pennant import PennantServiceProvider

    manager = FeatureManager(None)
    manager.define("builtin", max)                                                                       # a callable whose signature cannot be inspected receives the scope
    manager.store = lambda name=None: ArrayStore()
    assert await manager.resolve_value("builtin", "four") == "u"
    db_default = Application.configure(tmp_path / "db").with_config({"session.driver": "array", "pennant.database": True}).create()
    db_default.register(PennantServiceProvider)
    assert db_default.make("config").get("pennant.default") == "database"
    preset = Application.configure(tmp_path / "preset").with_config({"session.driver": "array", "pennant.default": "database"}).create()
    preset.register(PennantServiceProvider)
    assert preset.make("config").get("pennant.default") == "database"
    skipped = Application.configure(tmp_path / "skip").with_config({"session.driver": "array"}).create()
    PennantServiceProvider.ignore_migrations = True
    try:
        skipped.register(PennantServiceProvider)
        assert skipped.migration_paths == []
    finally:
        PennantServiceProvider.ignore_migrations = False
