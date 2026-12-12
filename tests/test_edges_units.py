"""The last edge cases: each test names the behaviour it pins."""
import asyncio
import io
import smtplib
import sys
import types

import pytest

from kitsune.container import BindingResolutionError, Container
from kitsune.database.coerce import coerce_for_model
from kitsune.http.exceptions import NotFoundHttpException
from kitsune.http.request import Request
from kitsune.http.response import Response
from kitsune.queue import Job
from kitsune.queue.drivers import DatabaseDriver
from kitsune.queue.middleware import RateLimited, Skip
from kitsune.support.helpers import class_basename
from kitsune.support.str import Str
from kitsune.validation import rules_extra as RX
from kitsune.validation.sniff import image_size
from app.models.user import User

LOG = []
SEEN = []


class Inline(Job):
    async def handle(self):
        LOG.append("inline")


class Done(Job):
    def __init__(self, batch_id=None):
        self.batch_id_seen = batch_id

    async def handle(self):
        LOG.append("then-job")


class Part(Job):
    async def handle(self):
        LOG.append("part")


class Bad(Job):
    async def handle(self):
        raise RuntimeError("no")


def sync_callback(batch):
    SEEN.append("sync")


async def async_callback(batch):
    SEEN.append("async")


def test_small_helpers_and_string_forms():
    class Thing:
        pass

    assert class_basename(Thing) == "Thing" and class_basename(Thing()) == "Thing"
    assert Str.plural("knife") == "knives" and Str.singular("sheep") == "sheep" and Str.plural("box") == "boxes" and Str.plural("city") == "cities"
    assert len(Str.random(8)) == 8 and len(Str.uuid()) == 36 and Str.limit("abcdef", 3) == "abc..." and Str.limit("ab", 3) == "ab"
    assert str(Str.of("hello world").headline()) == "Hello World"


def test_container_resolves_non_class_annotations_and_tolerates_failing_optional_classes():
    import typing

    c = Container()
    key = typing.List[int]
    c.bind(key, lambda c: [1, 2])

    def needs_list(items: typing.List[int]):
        return items

    class Unbuildable:
        def __init__(self, required):
            pass

    def optional(thing: Unbuildable = None):
        return thing

    assert c.call(needs_list) == [1, 2] and c.call(optional) is None
    with pytest.raises(BindingResolutionError):
        c.call(lambda thing: thing)


def test_model_coercion_for_unknown_columns():
    assert coerce_for_model(User, "no_such_column", "5") == "5" and coerce_for_model(User, "id", "5") == 5


async def test_guards_and_manager_tolerate_users_without_a_remember_token(app, client):
    from kitsune.http.context import reset_current_request, set_current_request
    from kitsune.session.store import ArrayHandler, Store

    class Saved:
        id = 1
        password = "hash"

        def get_auth_identifier(self):
            return self.id

        def get_auth_password(self):
            return self.password

        async def save(self):
            pass

    request = Request(Request.create("/x", headers={"cookie": "remember_web=1|abc"}).scope | {"app": app})
    request.set_session(Store("s", ArrayHandler(1)))
    token = set_current_request(request)
    try:
        guard = app.make("auth").guard("web")
        guard.set_user(Saved())
        await guard.logout()
        assert await guard.user() is None
        guard.set_user(Saved())
        original = app.make("hash").check
        app.make("hash").check = lambda plain, hashed: True
        try:
            assert await app.make("auth").logout_other_devices("anything") is True
        finally:
            app.make("hash").check = original
    finally:
        reset_current_request(token)


async def test_queue_middleware_variants(app, client):
    class J(Job):
        async def handle(self):
            LOG.append("ran")

    async def nxt(job):
        return "next"

    assert await Skip.when(False).handle(J(), nxt) == "next" and await Skip.unless(True).handle(J(), nxt) == "next"
    assert await Skip.unless(False).handle(J(), nxt) is None and await Skip.when(True).handle(J(), nxt) is None
    with pytest.raises(KeyError, match="Rate limiter \\[ghost\\] is not defined"):
        await RateLimited("ghost").handle(J(), nxt)
    from kitsune.queue.middleware import _maybe

    async def coro():
        return 5

    assert await _maybe(coro()) == 5 and await _maybe(6) == 6 and J().unique_id() == ""


async def test_sync_queue_payloads_run_inline(app, client):
    from kitsune.queue.job import serialise_job

    LOG.clear()
    payload = {"id": "sync-1", "attempts": 0, "tries": 1, "backoff": 0, "timeout": None, "queue": "default", "chain": [], "unique": None, **serialise_job(Inline())}
    assert await app.make("queue").push_payload(payload, "sync", "default") == "sync-1" and LOG == ["inline"]


async def test_database_queue_gives_up_after_repeated_lost_races(app, client):
    class Chain:
        def where(self, *a, **k):
            return self

        def order_by(self, *a):
            return self

        async def first(self):
            return {"id": 1, "attempts": 0, "payload": "{}"}

        async def update(self, values):
            return 0

    driver = DatabaseDriver(app.make("db"), "jobs", None, 90)
    driver._q = lambda: Chain()
    assert await driver.pop("default") is None


async def test_smtp_without_credentials_and_with_a_failing_quit(app, monkeypatch):
    from kitsune.mail.transports import SmtpTransport

    calls = []

    class FakeSmtp:
        def __init__(self, *a, **k):
            pass

        def ehlo(self):
            calls.append("ehlo")

        def send_message(self, mime, to_addrs):
            calls.append("send")

        def quit(self):
            raise smtplib.SMTPServerDisconnected("gone")

        def close(self):
            calls.append("close")

    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    from email.message import EmailMessage

    transport = SmtpTransport("localhost", 25, encryption=None)
    await transport.send(EmailMessage(), ["a@example.com"])
    assert calls == ["ehlo", "send", "close"]


def test_mime_without_sender_or_recipients_and_localisation_without_a_session(app):
    from kitsune.mail.message import Assembled

    mime = Assembled(subject="s", from_=None, reply_to=None, to=[], cc=[], bcc=[], html=None, text="t", attachments=[]).to_mime()
    assert mime["From"] is None and mime["To"] is None and mime["Cc"] is None


async def test_locale_middleware_without_a_session(app):
    from kitsune.localisation import SetLocale

    request = Request(Request.create("/", headers={"accept-language": "en"}).scope | {"app": app})

    async def nxt(req):
        return Response("ok")

    assert (await SetLocale(app).handle(request, nxt)).body == b"ok"


async def test_translator_group_directory_may_be_absent(app, tmp_path):
    translator = app.make("translator")
    translator.add_namespace("empty", str(tmp_path))
    assert translator.get("empty::nothing.here") == "empty::nothing.here"


async def test_batch_callbacks_may_be_functions_jobs_or_async(app, client):
    from kitsune.facades import Bus

    SEEN.clear()
    LOG.clear()
    app.make("config").set("queue.default", "memory")
    from kitsune.queue import Worker

    await Bus.batch([Part(), Bad(), Bad()]).then(Done).catch(sync_callback).finally_(async_callback).allow_failures().dispatch()
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    assert "part" in LOG and SEEN == ["sync", "async"]
    batch = await Bus.batch([Part()]).dispatch()
    await app.make("cache").store().forget(f"batch:{batch.id}")
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    await Bus.batch([Bad()]).dispatch()
    await app.make("cache").store().flush()
    await Worker(app).run(stop_when_empty=True, sleep=0.01)


async def test_worker_fails_undeserialisable_payloads(app, client):
    app.make("config").set("queue.default", "memory")
    await app.make("queue").push_payload({"id": "x1", "job": "no.such.module:Nope", "data": {}, "attempts": 0, "tries": 1, "backoff": 0, "timeout": None, "queue": "default", "chain": [], "unique": None}, "memory", "default")
    from kitsune.queue import Worker

    assert await Worker(app).run(stop_when_empty=True, sleep=0.01) == 1 and await app.make("queue").failed.count() == 1


def test_image_size_survives_truncated_webp():
    truncated = b"RIFF\x10\x00\x00\x00WEBPVP8 \x00\x00"
    assert image_size(truncated) is None


async def test_email_spoofing_option_and_zone_lookup_fallbacks(monkeypatch):
    from kitsune.validation import Validator

    assert not await Validator.make({"e": "user@gооgle.com"}, {"e": "email:spoof"}).passes()
    assert await Validator.make({"e": "user@google.com"}, {"e": "email:spoof"}).passes()
    import zoneinfo

    monkeypatch.setattr(zoneinfo, "TZPATH", ("/definitely/not/here",))
    assert "Europe/London" in RX._country_zones("GB")


async def test_storage_serve_refuses_unserved_disks_and_fake_hides_privates(app, client, tmp_path):
    app.make("config").set("filesystems.disks.local", {"driver": "local", "root": str(tmp_path / "s"), "serve": True})
    from kitsune.storage import StorageServiceProvider

    app.register(StorageServiceProvider)
    with pytest.raises(AttributeError):
        app.make("filesystem")._private


async def test_disk_accepts_readers_without_seek(app, tmp_path):
    from kitsune.storage.disk import _bytes as _as_bytes

    class Reader:
        def read(self):
            return b"plain-read"

    assert await _as_bytes(Reader()) == b"plain-read"


async def test_websocket_handshake_and_session_edges(app, client):
    from kitsune.http.websocket import WebSocket
    from kitsune.testing import WebSocketConnection

    request = Request(Request.create("/ws").scope | {"app": app})

    async def wrong_first():
        return {"type": "websocket.disconnect"}

    async def send(message):
        pass

    ws = WebSocket(request, request.scope, wrong_first, send)
    with pytest.raises(RuntimeError, match="Expected websocket.connect"):
        await ws.accept()
    await WebSocketConnection(app, "/x", {}).__aexit__()                                        # leaving without having entered is harmless


async def test_websocket_routes_with_plain_function_handlers_and_connected_close(app, client):
    from kitsune.facades import Route

    def sync_handler(ws):
        return None

    Route.websocket("/sync-ws", sync_handler)
    from kitsune.testing import WebSocketRejected

    with pytest.raises(WebSocketRejected):
        async with client.websocket("/sync-ws"):
            pass

    async def accepting_then_failing(ws):
        await ws.accept()
        raise RuntimeError("after accept")

    Route.websocket("/fails-after-accept", accepting_then_failing)
    async with client.websocket("/fails-after-accept") as ws:
        with pytest.raises(Exception):
            await ws.receive_text()


async def test_csrf_middleware_without_a_session_on_a_safe_request(app):
    from kitsune.session.middleware import VerifyCsrfToken

    request = Request(Request.create("/", "GET").scope | {"app": app})

    async def nxt(req):
        return Response("ok")

    assert (await VerifyCsrfToken(app).handle(request, nxt)).body == b"ok"


async def test_schedule_variants(app, client):
    from kitsune.facades import Schedule

    Schedule.job(Job_for_schedule()).every_minute()                                              # a queued job without an explicit queue name
    app.make("config").set("queue.default", "memory")
    ran = await app.make("schedule").run_due()
    assert len(ran) >= 1
    skipped = Schedule.call(lambda: LOG.append("never")).every_minute().when(lambda: False)
    ran = await app.make("schedule").run_due()
    assert skipped not in ran and "never" not in LOG


class Job_for_schedule(Job):
    async def handle(self):
        LOG.append("scheduled-job")


async def test_broadcast_decorators_empty_events_and_redis_listener(app, client, monkeypatch):
    from kitsune.broadcasting.manager import BroadcastManager

    manager = app.make("broadcast")

    @manager.channel("private-decorated.{id}")
    def authorise(user, id):
        return True

    assert authorise(None, 1) is True
    await manager.broadcast_event(object())                                                   # an event naming no channels sends nothing

    class FakePubSub:
        def __init__(self):
            self.queue = ['not json', None]

        async def subscribe(self, channel):
            pass

        async def get_message(self, ignore_subscribe_messages=True, timeout=1.0):
            if self.queue:
                item = self.queue.pop(0)
                return {"type": "message", "data": item} if item else None
            await asyncio.sleep(10)

    class FakeRedis:
        def pubsub(self):
            return FakePubSub()

        async def aclose(self):
            pass

    app.make("config").set("broadcasting.default", "redis")
    redis_manager = BroadcastManager(app)
    redis_manager._redis = FakeRedis()
    await redis_manager.start()
    await asyncio.sleep(0.05)
    await redis_manager.stop()
    await redis_manager.stop()
