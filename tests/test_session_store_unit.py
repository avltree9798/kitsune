"""Session store behaviour, handlers' edge cases, cookie signing and the facade proxy."""
import json
import time

import pytest

from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.request import Request
from kitsune.session.proxy import CurrentSession
from kitsune.session.store import ArrayHandler, CookieHandler, FileHandler, SessionManager, Store, new_id


async def started(handler=None, sid=None):
    store = Store("s", handler or ArrayHandler(120), sid)
    await store.start()
    return store


async def test_lifecycle_persists_flashes_and_ages(tmp_path):
    handler = ArrayHandler(120)
    store = await started(handler)
    sid = store.id
    store.put("a.b", 1)
    store.put({"x": 1, "y": 2})
    store.push("list", "one")
    store.push("list", "two")
    store.flash("note", "hello")
    store.now("instant", "now")
    await store.save()
    assert not store.started
    again = await started(handler, sid)
    assert again.get("a.b") == 1 and again.all()["x"] == 1 and again.get("list") == ["one", "two"] and again.get("note") == "hello" and again.get("instant") is None
    assert again.has("a") and not again.has("zzz") and again.exists("a.b") and not again.exists("a.c")
    await again.save()
    third = await started(handler, sid)
    assert third.get("note") is None                                                          # flashed data lives for exactly one more request
    assert third.token() == store.token()


async def test_reflash_and_keep_extend_flash_lifetimes():
    handler = ArrayHandler(120)
    first = await started(handler)
    first.flash("a", 1)
    first.flash("b", 2)
    first.flash("a", 3)                                                                       # re-flashing replaces rather than duplicating
    assert first.get("_flash.new") == ["b", "a"]
    await first.save()
    second = await started(handler, first.id)
    second.reflash()
    await second.save()
    third = await started(handler, first.id)
    assert third.get("a") == 3 and third.get("b") == 2
    third.keep("a")
    await third.save()
    fourth = await started(handler, first.id)
    assert fourth.get("a") == 3 and fourth.get("b") is None


async def test_pull_forget_flush_counters_and_tokens():
    store = await started()
    store.put("k", "v")
    assert store.pull("k") == "v" and store.pull("k", "dflt") == "dflt" and store.get("k") is None
    store.put({"a": 1, "b": 2, "c": 3})
    store.forget("a", "b")
    assert store.get("a") is None and store.get("c") == 3
    assert store.increment("n") == 1 and store.increment("n", 5) == 6 and store.decrement("n") == 5 and store.decrement("n", 2) == 3
    old_token = store.token()
    store.regenerate_token()
    assert store.token() != old_token
    store.set_previous_url("/was-here")
    assert store.previous_url() == "/was-here"
    store.flush()
    assert store.all() == {}


async def test_regenerate_and_invalidate_remove_the_old_session_at_save_time():
    handler = ArrayHandler(120)
    store = await started(handler)
    store.put("keep", "me")
    await store.save()
    original = store.id
    store = await started(handler, original)
    assert store.regenerate() is True and store.id != original
    await store.save()
    assert handler.read(original) != ""                                                       # regenerate() without destroy leaves the old record to expire
    store = await started(handler, original)
    new = store.id
    store.invalidate()
    assert store.all() == {} and store.id != new
    await store.save()
    assert handler.read(original) == ""                                                       # invalidate() destroys it


async def test_corrupt_stored_data_and_unsafe_ids_start_fresh(tmp_path):
    handler = ArrayHandler(120)
    handler.write("a" * 40, "{not json")
    store = await started(handler, "a" * 40)
    assert list(store.all()) == ["_token"]
    assert Store("s", handler, "../../etc/passwd").id != "../../etc/passwd" and Store("s", handler, None).id and Store("s", handler, "short").id != "short"
    assert len(new_id()) == 40


def test_array_handler_expires_entries():
    handler = ArrayHandler(0)
    handler.write("e" * 40, "data")
    time.sleep(0.02)                                                                          # "older than 0 seconds" needs the clock to have moved
    assert handler.read("e" * 40) == "" and handler.read("never-existed") == ""
    handler.destroy("e" * 40)


def test_file_handler_is_safe_and_tolerant(tmp_path):
    handler = FileHandler(str(tmp_path / "sessions"), 120)
    sid = "f" * 40
    assert handler.read(sid) == ""
    handler.write(sid, "payload")
    assert handler.read(sid) == "payload"
    handler.destroy(sid)
    handler.destroy(sid)                                                                      # already gone
    handler.destroy("../../etc/passwd")                                                       # unsafe: ignored, not followed
    with pytest.raises(ValueError):
        handler._file("../escape")
    expired = FileHandler(str(tmp_path / "expired"), 0)
    expired.write(sid, "x")
    time.sleep(0.02)
    assert expired.read(sid) == ""


def test_cookie_handler_round_trips_and_forgives_garbage():
    handler = CookieHandler()
    assert handler.read("x") == ""
    handler.write("x", json.dumps({"a": "é"}))
    assert json.loads(handler.read("x")) == {"a": "é"}
    handler.payload = "!!!not-base64!!!"
    assert handler.read("x") == ""
    handler.payload = "/w=="                                                                   # valid base64, invalid UTF-8
    assert handler.read("x") == ""
    handler.write("x", "y")
    handler.destroy("x")
    assert handler.payload == ""


def test_manager_builds_each_driver_and_signs_ids(app):
    manager = SessionManager(app)
    config = app.make("config")
    for driver, cls in (("array", ArrayHandler), ("file", FileHandler), ("cookie", CookieHandler)):
        config.set("session.driver", driver)
        assert isinstance(manager.handler(), cls)
    config.set("session.driver", "array")
    assert manager.handler() is manager.handler()
    config.set("session.driver", "database")
    assert manager.handler().table == "sessions"
    config.set("session.driver", "cache")
    assert type(manager.handler()).__name__ == "CacheHandler"
    config.set("session.driver", "carrier-pigeon")
    with pytest.raises(ValueError, match="Unsupported session driver"):
        manager.handler()
    config.set("session.driver", "array")
    assert manager.build("z" * 40).id == "z" * 40 and manager.build().name == config.get("session.cookie", "kitsune_session")

    sid = new_id()
    signed = manager.sign(sid)
    assert signed.startswith(sid + ".") and manager.unsign(signed) == sid
    assert manager.unsign(None) is None and manager.unsign("") is None and manager.unsign(sid) is None and manager.unsign(sid + ".forged") is None
    assert manager.unsign(new_id() + "." + signed.split(".", 1)[1]) is None                 # a signature only fits its own id
    config.set("app.key", None)
    assert manager.sign(sid) == sid and manager.unsign(sid) == sid and manager.unsign("") is None


def test_the_session_facade_proxy_needs_a_request_with_a_session():
    proxy = CurrentSession()
    with pytest.raises(RuntimeError, match="no active session"):
        proxy.get("x")
    request = Request.create()
    token = set_current_request(request)
    try:
        with pytest.raises(RuntimeError, match="no active session"):
            proxy.get("x")
        request.set_session(Store("s", ArrayHandler(1)))
        proxy.put("k", "v")
        assert proxy.get("k") == "v"
    finally:
        reset_current_request(token)
