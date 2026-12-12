"""The final unreached branches."""
import io

import pytest

from kitsune.console.command import Output
from kitsune.console.installer import create_project
from kitsune.container import BindingResolutionError, Container
from kitsune.facades import Broadcast, Route
from kitsune.foundation import Application
from kitsune.queue import Job, Worker
from kitsune.validation import Rule, Validator

LOG = []


async def errors_for(data, rules, **kw):
    v = Validator.make(data, rules, **kw)
    await v.fails()
    return v.errors().to_dict()


async def test_validator_rule_shapes_and_attribute_names():
    assert (await Validator.make({"a": [1, "x"], "b": 5}, {"a.*": "integer", "a.0": "required", "b.*": "required"}).fails()) is True
    assert await Validator.make({"a": "x"}, {"a": Rule.in_(["x"])}).passes()                         # a single rule object, not wrapped in a list
    assert await Validator.make({"a": "x"}, {"a": [":ignored", "required"]}).passes()
    assert Validator._split_pipes("required|regex:/a|b") == ["required", "regex:/a|b"]                  # an unterminated regex swallows the rest
    assert Validator._split_pipes("regex:/a|b/|min:1") == ["regex:/a|b/", "min:1"]
    assert "required" in " ".join((await errors_for({}, {"a": "nullable|required"}))["a"])             # nullable doesn't excuse an absent value from implicit rules
    assert await Validator.make({}, {"a": "nullable|string"}).passes()
    blank_object = Validator.make({"a": ""}, {"a": [Rule.in_(["x"])]})
    assert await blank_object.passes()                                                                  # empty values skip non-implicit rule objects

    class Fails:
        implicit = True

        def validate(self, attribute, value, fail, validator=None):
            fail("Always.")

    class Second:
        implicit = True

        def validate(self, attribute, value, fail, validator=None):
            fail("Second.")

    assert (await errors_for({"a": 1}, {"a": ["bail", Fails(), Second()]}))["a"] == ["Always."]
    assert len((await errors_for({"a": 1}, {"a": [Fails(), Second()]}))["a"]) == 2
    assert (await errors_for({"items": [{"name": ""}]}, {"items.*.name": "required"}, attributes={"items.*.name": "Item name"}))["items.0.name"] == ["The Item name field is required."]
    assert (await errors_for({"x": ""}, {"x": "required"}, attributes={"x": "Ex"}))["x"] == ["The Ex field is required."]


def test_container_raises_for_required_but_unbuildable_classes():
    class Unbuildable:
        def __init__(self, required):
            pass

    with pytest.raises(BindingResolutionError):
        Container().call(lambda thing: thing, {})
    with pytest.raises(BindingResolutionError):
        Container().call(_requires_unbuildable)


class Unbuildable2:
    def __init__(self, required):
        pass


def _requires_unbuildable(thing: Unbuildable2):
    return thing


async def test_email_spoof_option_with_unicode_filter():
    assert not await Validator.make({"e": "user@gооgle.com"}, {"e": "email:spoof,filter_unicode"}).passes()
    assert await Validator.make({"e": "user@exämple.com"}, {"e": "email:spoof,filter_unicode"}).passes()


async def test_router_registrar_and_storage_serve(app, client, tmp_path):
    router = app.make("router")
    assert router.without_middleware("csrf")._attrs["without_middleware"] == ["csrf"]
    app.make("config").set("filesystems.disks.sealed", {"driver": "local", "root": str(tmp_path / "sealed")})
    app.make("config").set("filesystems.disks.open", {"driver": "local", "root": str(tmp_path / "open"), "serve": True})
    from kitsune.storage import StorageServiceProvider

    provider = StorageServiceProvider(app)
    provider.boot()
    serve = next(r for r in router.routes if r.name_ == "storage.serve")
    with pytest.raises(Exception) as caught:
        await serve.action(disk="sealed", path="x.txt")
    assert caught.value.status_code == 404
    with pytest.raises(Exception) as traversal:
        await serve.action(disk="open", path="../../etc/passwd")                                    # a served disk still refuses to leave its root
    assert traversal.value.status_code == 404


async def test_queued_listeners_for_string_events_and_event_objects_with_sync_or_async_handlers(app, client):
    from kitsune.events.queued import CallQueuedListener

    class Ev:
        def __init__(self):
            self.n = 1

    events = app.make("events")
    events.listen("evt.async", AsyncStringListener)
    events.listen(Ev, SyncEventListener)
    await CallQueuedListener(AsyncStringListener, "evt.async", args=(1,)).handle()
    assert LOG == ["async-string"]


class AsyncStringListener:
    should_queue = True

    async def handle(self, a):
        LOG.append("async-string")


class SyncEventListener:
    should_queue = True

    def handle(self, event):
        LOG.append("sync-event")


class PlainEvent:
    def __init__(self):
        self.n = 1


async def test_sync_event_listener_runs_from_the_queue(app, client):
    from kitsune.events.queued import CallQueuedListener

    LOG.clear()
    app.make("events").listen(PlainEvent, SyncEventListener)
    await CallQueuedListener(SyncEventListener, PlainEvent()).handle()
    assert LOG == ["sync-event"]


class Success(Job):
    async def handle(self):
        LOG.append("ok")


class AfterBatch(Job):
    def __init__(self, batch_id=None):
        pass

    async def handle(self):
        LOG.append("after-batch")


async def test_a_successful_batch_dispatches_its_then_job(app, client):
    from kitsune.facades import Bus

    LOG.clear()
    app.make("config").set("queue.default", "memory")
    await Bus.batch([Success()]).then(AfterBatch).dispatch()
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    assert "after-batch" in LOG


async def test_schedule_skips_events_whose_lock_is_taken(app, client):
    from kitsune.facades import Schedule

    ran = []
    Schedule.call(lambda: ran.append(1)).every_minute().on_one_server()
    first = await app.make("schedule").run_due()
    second = await app.make("schedule").run_due()
    assert len(first) == 1 and second == [] and ran == [1]


async def test_unsubscribing_when_not_subscribed_and_leaving_presence_channels(app, client):
    from app.models.user import User

    user = await User.create({"name": "P", "email": "p@example.com", "password": "x"})
    client.acting_as(user)
    async with client.websocket("/broadcasting/socket") as ws:
        await ws.receive_json()
        await ws.send_json({"action": "unsubscribe", "channel": "never-joined"})
        assert (await ws.receive_json())["event"] == "unsubscribed"
        await ws.send_json({"action": "subscribe", "channel": "public-chan"})
        assert (await ws.receive_json())["event"] == "subscribed"
        await ws.send_json({"action": "unsubscribe", "channel": "public-chan"})
        assert (await ws.receive_json())["event"] == "unsubscribed"
        await ws.send_json({"action": "subscribe", "channel": "presence-room.1"})
        assert (await ws.receive_json())["event"] == "subscribed"
        await ws.receive_json()
        await app.make("broadcast")._update_members("presence-room.1", lambda m: m.clear())
        await ws.send_json({"action": "unsubscribe", "channel": "presence-room.1"})
        assert (await ws.receive_json())["event"] == "unsubscribed"


async def test_schedule_work_sleeps_between_minutes(app, tmp_path, monkeypatch):
    path = create_project("sw", tmp_path)
    project = Application.configure(path).with_config({"session.driver": "array"}).create()
    import asyncio

    slept = []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        slept.append(seconds)
        await real_sleep(0.06)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    out = Output(io.StringIO(), colour=False)
    assert await project.make("console").run(["schedule:work", "--max-minutes=0.0005"], out) == 0
    assert slept and 0 < slept[0] <= 60


def test_serve_twice_does_not_duplicate_the_path_entry(tmp_path, monkeypatch):
    import sys

    path = create_project("srv", tmp_path)
    monkeypatch.chdir(path)
    app = Application.configure(path).with_config({"session.driver": "array"}).create()
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    kernel = app.make("console")
    assert kernel.main(["serve"]) == 0 and kernel.main(["serve"]) == 0
    assert sys.path.count(str(path)) == 1


async def test_websocket_errors_before_and_after_accepting(app, client):
    from kitsune.testing import WebSocketRejected

    async def explodes_early(ws):
        raise RuntimeError("before accept")

    async def accepts_then_explodes(ws):
        await ws.accept()
        raise RuntimeError("after accept")

    Route.websocket("/early-fail", explodes_early)
    Route.websocket("/late-fail", accepts_then_explodes)
    with pytest.raises(WebSocketRejected) as rejected:
        async with client.websocket("/early-fail"):
            pass
    assert rejected.value.code == 1011
    async with client.websocket("/late-fail") as ws:
        with pytest.raises(Exception, match="1011"):
            await ws.receive_text()


async def test_a_client_leaving_mid_receive_is_not_an_error(app, client):
    reported = []
    app.make("exception.handler").report(lambda exc: reported.append(exc))
    finished = []

    async def waits(ws):
        await ws.accept()
        try:
            await ws.receive_text()
        finally:
            finished.append(True)

    Route.websocket("/waits", waits)
    async with client.websocket("/waits"):
        pass
    import asyncio

    await asyncio.sleep(0.05)
    assert finished == [True] and reported == []


async def test_disk_missing_rejects_traversal_in_the_served_route(app, client, tmp_path):
    from kitsune.storage.disk import PathTraversalError

    disk = app.make("filesystem").disk("local")
    with pytest.raises(PathTraversalError):
        disk.path("../../etc/passwd")
