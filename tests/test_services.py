"""Hashing, gate/policies, events, cache, logging, session store, config/env and string helpers."""
import json

import pytest

from kitsune.auth.hashing import HashManager
from kitsune.config import Repository
from kitsune.events import Dispatcher
from kitsune.facades import Cache, Event, Gate, Log
from kitsune.http.exceptions import AuthorisationException
from kitsune.session.store import Store, ArrayHandler, FileHandler
from kitsune.support import Str, data_get, data_set, env
from kitsune.support.dotenv import parse


# -- hashing ---------------------------------------------------------------------------------------
def test_scrypt_and_pbkdf2_hashes_verify_and_are_salted():
    h = HashManager()
    for driver, opts in (("scrypt", {"n": 16}), ("pbkdf2", {"rounds": 1000})):
        a, b = h.make("pw", driver=driver, **opts), h.make("pw", driver=driver, **opts)
        assert a != b and h.check("pw", a) and not h.check("PW", a) and not h.check("", a)
    assert not h.check("pw", "") and not h.check("pw", None) and not h.check("pw", "$scrypt$garbage") and not h.check("pw", "plain")
    assert h.info(h.make("x", n=16))["algo"] == "scrypt"


def test_needs_rehash_detects_weaker_parameters(app):
    h = app.make("hash")
    strong = h.make("x")
    assert not h.needs_rehash(strong)
    assert h.needs_rehash(h.make("x", n=32))
    assert h.needs_rehash(h.make("x", driver="pbkdf2", rounds=1000))


# -- gate ----------------------------------------------------------------------------------------------
class Doc:
    def __init__(self, owner): self.owner = owner


class U:
    def __init__(self, id): self.id = id


async def test_gate_abilities_policies_before_after_and_guests(app):
    gate = app.make("gate")
    gate.define("edit-doc", lambda user, doc: user.id == doc.owner)
    assert await gate.for_user(U(1)).allows("edit-doc", Doc(1)) and await gate.for_user(U(2)).denies("edit-doc", Doc(1))
    assert await gate.allows("edit-doc", Doc(1)) is False                                  # guest: denied by default
    gate.define("peek", lambda user=None: True)
    assert await gate.allows("peek")                                                      # optional user: guests allowed

    class DocPolicy:
        def update(self, user, doc): return user.id == doc.owner
        def create(self, user): return user.id == 1

    gate.policy(Doc, DocPolicy)
    assert await gate.for_user(U(1)).allows("update", Doc(1)) and not await gate.for_user(U(2)).allows("update", Doc(1))
    assert await gate.for_user(U(1)).allows("create", Doc) and not await gate.for_user(U(2)).allows("create", Doc)
    with pytest.raises(AuthorisationException):
        await gate.for_user(U(2)).authorise("update", Doc(1))
    gate.before(lambda user, ability, *a: True if user and user.id == 99 else None)
    assert await gate.for_user(U(99)).allows("update", Doc(1))
    assert await gate.for_user(U(1)).any(["nope", "update"], Doc(1)) and await gate.for_user(U(1)).none(["nope"], Doc(1))
    assert await gate.for_user(U(1)).check(["update", "edit-doc"], Doc(1))


async def test_gate_response_messages(app):
    gate = app.make("gate")
    gate.define("secret", lambda user: gate.deny("Nope, not today."))
    with pytest.raises(AuthorisationException, match="Nope, not today."):
        await gate.for_user(U(1)).authorise("secret")


# -- events ----------------------------------------------------------------------------------------------
class Registered:
    def __init__(self, name): self.name = name


async def test_dispatcher_class_string_wildcard_subscribers_and_decorator():
    d = Dispatcher()
    got = []
    d.listen(Registered, lambda e: got.append(("fn", e.name)))

    class L:
        async def handle(self, e): got.append(("cls", e.name))

    d.listen(Registered, L)
    d.listen("user.*", lambda *a: got.append(("wild", a)))

    @d.listen("ping")
    def ping(x): got.append(("ping", x))

    await d.dispatch(Registered("ann"))
    await d.dispatch("user.created", 1, 2)
    await d.dispatch("ping", "pong")
    assert got == [("fn", "ann"), ("cls", "ann"), ("wild", (1, 2)), ("ping", "pong")]
    assert d.has_listeners("ping") and not d.has_listeners("nobody")
    d.forget("ping")
    assert not d.has_listeners("ping")


async def test_event_fake_records_and_asserts(app):
    fake = Event.fake()
    await app.make("events").dispatch(Registered("zed"))
    fake.assert_dispatched(Registered, lambda e: e.name == "zed", times=1)
    fake.assert_not_dispatched("other")
    with pytest.raises(AssertionError):
        fake.assert_nothing_dispatched()


# -- cache ---------------------------------------------------------------------------------------------------
async def test_cache_store_operations(app):
    assert await Cache.get("k", "dflt") == "dflt"
    await Cache.put("k", 1, 60)
    assert await Cache.get("k") == 1 and await Cache.has("k") and await Cache.missing("zz")
    assert await Cache.add("k", 2) is False and await Cache.add("new", 2) is True
    assert await Cache.pull("k") == 1 and not await Cache.has("k")
    assert await Cache.remember("r", 60, lambda: "computed") == "computed" and await Cache.remember("r", 60, lambda: "again") == "computed"
    assert await Cache.increment("n") == 1 and await Cache.increment("n", 4) == 5 and await Cache.decrement("n") == 4
    await Cache.forever("f", "x")
    await Cache.flush()
    assert not await Cache.has("f")


async def test_cache_entries_expire(app):
    await Cache.put("short", 1, 0)
    import asyncio

    await asyncio.sleep(0.01)
    assert not await Cache.has("short")


# -- logging ---------------------------------------------------------------------------------------------------
def test_log_channels_write_files_with_context(tmp_path, app):
    app.make("config").set("logging", {"default": "single", "channels": {"single": {"driver": "single", "path": str(tmp_path / "x.log")}}})
    app.forget_instance("log")
    log = app.make("log")
    log.info("hello", {"id": 7})
    log.error("bad")
    log.close()
    text = (tmp_path / "x.log").read_text()
    assert "INFO: hello" in text and '{"id": 7}' in text and "ERROR: bad" in text


# -- session store -------------------------------------------------------------------------------------------------
async def test_session_store_flash_lifecycle_and_path_safety(tmp_path):
    store = Store("s", ArrayHandler(5))
    await store.start()
    store.flash("msg", "hi")
    store.put("keep", 1)
    await store.save()
    again = Store("s", store.handler, store.id)
    await again.start()
    assert again.get("msg") == "hi"            # survives exactly one more request
    await again.save()
    third = Store("s", store.handler, store.id)
    await third.start()
    assert third.get("msg") is None and third.get("keep") == 1
    # a hostile session id never reaches the filesystem
    handler = FileHandler(str(tmp_path), 5)
    for bad in ("../../etc/passwd", "a/b", "x" * 41, ""):
        s = Store("s", handler, bad)
        assert s.id != bad
        with pytest.raises(ValueError):
            handler._file(bad)
    assert Store("s", handler).id.isalnum()


# -- config / env / helpers -----------------------------------------------------------------------------------------------
def test_config_dot_access_and_env_casting(monkeypatch):
    c = Repository({"a": {"b": 1}})
    c.set("a.c.d", 2)
    assert c.get("a.b") == 1 and c.get("a.c.d") == 2 and c.get("x.y", "z") == "z" and c.has("a.c")
    c.forget("a.b")
    assert not c.has("a.b")
    for raw, want in (("true", True), ("false", False), ("null", None), ("empty", ""), ("(true)", True), ("plain", "plain")):
        monkeypatch.setenv("KITSUNE_T", raw)
        assert env("KITSUNE_T") == want
    assert env("KITSUNE_MISSING_VAR", "d") == "d"


def test_dotenv_parser_handles_quotes_comments_and_interpolation():
    vals = parse('A=1\n# c\nB="two words" # trailing\nC=\'single #not-comment\'\nexport D=${A}x\nBAD LINE\nE=\n')
    assert vals == {"A": "1", "B": "two words", "C": "single #not-comment", "D": "1x", "E": ""}


def test_str_helpers():
    assert Str.snake("UserProfileID") == "user_profile_id" and Str.studly("my_var-name") == "MyVarName" and Str.camel("my_var") == "myVar"
    assert Str.slug("Héllo Wörld!") == "hello-world" and Str.kebab("FooBar") == "foo-bar"
    assert [Str.plural(w) for w in ("post", "city", "box", "person", "sheep")] == ["posts", "cities", "boxes", "people", "sheep"]
    assert [Str.singular(w) for w in ("posts", "cities", "boxes", "people", "status")] == ["post", "city", "box", "person", "status"]
    assert Str.is_("api/*", "api/users") and not Str.is_("api/*", "web") and Str.limit("abcdef", 3) == "abc..."
    d = {}
    data_set(d, "a.b.c", 1)
    assert d == {"a": {"b": {"c": 1}}} and data_get({"x": [{"n": 1}, {"n": 2}]}, "x.*.n") == [1, 2]
