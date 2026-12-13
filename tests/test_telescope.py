"""Telescope: every watcher, batches, redaction, filtering and tagging, storage queries, the dashboard API and the commands."""
import asyncio
import io
import logging
import re

import httpx
import pytest

from kitsune.console.command import Output
from kitsune.facades import Cache, Event, Http, Log, Mail, Route
from kitsune.mail import Content, Envelope, Mailable
from kitsune.notifications import Notification
from kitsune.queue import Job, Worker
from kitsune.telescope import HIDDEN, IncomingEntry, Telescope, redact, trim
from kitsune.telescope.watchers import ALL_WATCHERS, DumpWatcher
from app.models.user import User

LOG = []


class Pinged(Job):
    async def handle(self):
        LOG.append("pinged")


class Exploding(Job):
    tries = 1

    async def handle(self):
        raise RuntimeError("job blew up")


class Welcome(Mailable):
    def envelope(self):
        return Envelope(subject="Hello there", to=["x@example.com"])

    def content(self):
        return Content(html="<p>Hi</p>", plain="Hi")


class Notified(Notification):
    def via(self, notifiable):
        return ["database"]

    def to_array(self, notifiable):
        return {"x": 1}


class Happened:
    def __init__(self):
        self.thing = "value"


@pytest.fixture(autouse=True)
def reset(app):
    LOG.clear()
    telescope = app.make("telescope")
    telescope._filter = telescope._tag = telescope._auth = None
    telescope.recording = True
    app.make("config").set("queue.default", "memory")


async def entries(app, type_=None, **kw):
    return await app.make("telescope").storage().get(type_, take=200, **kw)


def route(path, handler):
    Route.get(path, handler).middleware("web")


# ---- requests -----------------------------------------------------------------------------------------------------------------------------------
async def test_requests_are_recorded_after_the_response_with_redacted_secrets(app, client):
    route("/hello", lambda: {"hello": "world"})
    Route.post("/login-attempt", lambda: {"ok": True}).middleware("web")
    await client.get_json("/hello", params={"q": "1"}, headers={"Authorization": "Bearer top-secret", "Cookie": "a=b", "X-Other": "visible"})
    await client.post_json("/login-attempt", {"email": "a@b.co", "password": "hunter2", "nested": {"token": "t", "keep": "k"}})
    requests = await entries(app, "request")
    post, get = requests[0]["content"], requests[1]["content"]
    assert get["uri"] == "/hello?q=1" and get["method"] == "GET" and get["response_status"] == 200 and '"hello"' in get["response"] and get["duration"] >= 0 and get["controller_action"]
    assert get["headers"]["authorization"] == HIDDEN and get["headers"]["cookie"] == HIDDEN and get["headers"]["x-other"] == "visible" and get["middleware"] == ["web"]
    assert post["payload"]["password"] == HIDDEN and post["payload"]["nested"] == {"token": HIDDEN, "keep": "k"} and post["payload"]["email"] == "a@b.co"
    assert "hunter2" not in str(requests) and "top-secret" not in str(requests)


async def test_a_batch_groups_everything_a_request_did(app, client):
    from app.models.post import Post

    async def handler():
        await Post.create({"title": "In a batch"})
        await Cache.put("k", "v", 60)
        await Cache.get("k")
        await Cache.get("never-set")
        await Cache.forget("k")
        Log.info("handled", {"x": 1})
        await Event.dispatch("custom.event", 1)
        return {"ok": 1}

    route("/batchy", handler)
    await client.get_json("/batchy")
    request = (await entries(app, "request"))[0]
    batch = await app.make("telescope").storage().get(None, batch_id=request["batch_id"], take=200)
    kinds = {e["type"] for e in batch}
    assert {"request", "query", "model", "cache", "log", "event"} <= kinds
    cache_ops = [(e["content"]["type"], e["content"]["key"]) for e in batch if e["type"] == "cache"]
    assert ("set", "k") in cache_ops and ("hit", "k") in cache_ops and ("missed", "never-set") in cache_ops and ("forget", "k") in cache_ops
    assert all(e["batch_id"] == request["batch_id"] for e in batch)
    assert not any("telescope_" in e["content"].get("sql", "") for e in batch)                        # Telescope never records its own writes
    assert not any(e["content"].get("key", "").startswith("telescope:") for e in batch if e["type"] == "cache")
    queries = [e for e in batch if e["type"] == "query"]
    assert any("INSERT" in q["content"]["sql"].upper() and "posts" in q["content"]["sql"] for q in queries) and all(q["family_hash"] for q in queries)
    model = next(e for e in batch if e["type"] == "model")
    assert model["content"]["action"] == "created" and re.fullmatch(r"app\.models\.post\.Post:\d+", model["content"]["model"]) and model["tags"] == [model["content"]["model"].rsplit(".", 1)[1]]
    log = next(e for e in batch if e["type"] == "log")
    assert log["content"]["level"] == "info" and log["content"]["message"].startswith("handled") and log["content"]["context"] == {"x": 1}
    assert next(e for e in batch if e["type"] == "event")["content"]["name"] == "custom.event"


async def test_the_dashboard_and_ignored_paths_are_not_recorded(app, client):
    app.make("config").set("telescope.ignore_paths", ["health*", "/ignored/*"])
    route("/healthz", lambda: "ok")
    route("/ignored/thing", lambda: "ok")
    route("/counted", lambda: "ok")
    app.make("telescope").authorised = lambda user: _true()
    for path in ("/healthz", "/ignored/thing", "/counted", "/telescope/api/entries"):
        await client.get(path)
    uris = {e["content"]["uri"] for e in await entries(app, "request")}
    assert uris == {"/counted"}


async def _true():
    return True


# ---- exceptions, jobs, commands, schedule ----------------------------------------------------------------------------------------------------------
async def test_exceptions_are_recorded_with_a_family_hash(app, client):
    def boom():
        raise ValueError("kaboom")

    route("/boom", boom)
    await client.get_json("/boom")
    await client.get_json("/boom")
    found = await entries(app, "exception")
    assert len(found) == 2 and found[0]["content"]["class"] == "builtins.ValueError" and found[0]["content"]["message"] == "kaboom" and found[0]["content"]["trace"][-1]["function"] == "boom"
    assert found[0]["family_hash"] == found[1]["family_hash"] and found[0]["tags"] == ["ValueError"]
    assert len(await entries(app, "exception", family_hash=found[0]["family_hash"])) == 2


async def test_jobs_get_a_batch_with_their_queries_and_outcome(app, client):
    from kitsune.facades import Queue

    route("/queue-it", lambda: _queue_it())
    await client.get_json("/queue-it")
    pending = (await entries(app, "job"))[0]
    assert pending["content"]["status"] == "pending" and pending["content"]["name"] == "Pinged" and pending["tags"] == ["Pinged"]
    await Worker(app).run("memory", None, 0.01, stop_when_empty=True)
    await Queue.push(Exploding())
    await Worker(app).run("memory", None, 0.01, stop_when_empty=True)
    jobs = await entries(app, "job")
    statuses = [(j["content"]["name"], j["content"]["status"]) for j in jobs]
    assert ("Pinged", "processed") in statuses and ("Exploding", "failed") in statuses
    failed = next(j for j in jobs if j["content"]["status"] == "failed")
    assert failed["content"]["exception"] == {"class": "RuntimeError", "message": "job blew up"} and failed["tags"] == ["failed", "Exploding"] and failed["content"]["data"] == "{}"
    processed = next(j for j in jobs if j["content"]["status"] == "processed")
    assert processed["batch_id"] != pending["batch_id"]                                               # the worker's job runs in its own batch


async def _queue_it():
    from kitsune.facades import Queue

    await Queue.push(Pinged())
    return {"queued": True}


async def test_commands_and_scheduled_tasks_are_recorded(app, client):
    from kitsune.facades import Schedule

    out = Output(io.StringIO(), colour=False)
    await app.make("console").run(["telescope:clear"], out)                                           # ignored by default
    await app.make("console").run(["about"], out)
    commands = await entries(app, "command")
    assert [c["content"]["command"] for c in commands] == ["about"] and commands[0]["content"]["exit_code"] == 0 and commands[0]["tags"] == ["about"]
    Schedule.call(lambda: None).every_minute().name("noop")
    Schedule.call(lambda: 1 / 0).every_minute().name("failing")
    await app.make("schedule").run_due()
    runs = {e["content"]["description"]: e for e in await entries(app, "schedule")}
    assert runs["noop"]["content"]["exit_code"] == 0 and runs["failing"]["content"]["exit_code"] == 1 and runs["failing"]["tags"] == ["failed"] and "division" in runs["failing"]["content"]["output"]


# ---- mail, notifications, http client, views, gates, batches, redis, dumps -------------------------------------------------------------------------
async def test_mail_notifications_and_http_calls(app, client):
    async def handler():
        await Mail.send(Welcome())
        user = await User.create({"name": "N", "email": "n@example.com", "password": "x"})
        await user.notify(Notified())
        Http.fake({"api.example.test/*": Http.response({"fine": True}, 200), "bad.example.test/*": Http.response("nope", 500)})
        await Http.get("https://api.example.test/ok")
        await Http.post("https://bad.example.test/fail", {"a": 1})
        return {"done": 1}

    route("/outbound", handler)
    await client.get_json("/outbound")
    mail = (await entries(app, "mail"))[0]
    assert mail["content"]["subject"] == "Hello there" and mail["content"]["to"] == ["x@example.com"] and "<p>Hi</p>" in mail["content"]["html"] and mail["tags"] == ["x@example.com"]
    notification = (await entries(app, "notification"))[0]
    assert notification["content"]["channel"] == "database" and notification["content"]["notification"].endswith("Notified") and notification["tags"] == ["database"]
    calls = {e["content"]["uri"]: e for e in await entries(app, "client_request")}
    assert calls["https://api.example.test/ok"]["content"]["response_status"] == 200 and calls["https://api.example.test/ok"]["tags"] == [] and "fine" in calls["https://api.example.test/ok"]["content"]["response"]
    assert calls["https://bad.example.test/fail"]["tags"] == ["failed"] and calls["https://bad.example.test/fail"]["content"]["method"] == "POST"


async def test_failed_http_calls_record_the_error(app, client):
    from kitsune.client import HttpClient

    async def handler():
        try:
            await Http.get("http://127.0.0.1:1/unreachable")
        except Exception:
            pass
        return {"ok": 1}

    route("/unreachable", handler)
    await client.get_json("/unreachable")
    call = (await entries(app, "client_request"))[0]
    assert call["tags"] == ["failed"] and "error" in call["content"] and call["content"]["response_status"] is None
    assert HttpClient.taps is not None


async def test_views_gates_batches_redis_and_dumps(app, client):
    from kitsune.facades import Bus

    user = await User.create({"name": "G", "email": "g@example.com", "password": "x"})
    app.make("gate").define("see-secret", lambda u, thing=None: u is not None and u.name == "G")
    client.acting_as(user)

    async def handler(request):
        await app.make("gate").allows("see-secret", user)
        await app.make("gate").denies("unknown-ability")
        await Bus.batch([Pinged(), Pinged()]).name("two pings").dispatch()
        for watcher in app.make("telescope").watchers:
            if isinstance(watcher, DumpWatcher):
                watcher.dump({"debug": [1, 2]})
        return app.make("view").make("welcome", {"title": "x"}).render()

    route("/mixed", handler)
    await client.get("/mixed")
    gates = {e["content"]["ability"]: e for e in await entries(app, "gate")}
    assert gates["see-secret"]["content"]["result"] == "allowed" and gates["see-secret"]["content"]["arguments"] == [f"User:{user.id}"] and gates["see-secret"]["content"]["user"] == user.id
    assert gates["unknown-ability"]["content"]["result"] == "denied" and gates["unknown-ability"]["tags"] == ["unknown-ability"]
    assert (await entries(app, "view"))[0]["content"]["name"] == "welcome" and "title" in (await entries(app, "view"))[0]["content"]["data"]
    batch = (await entries(app, "batch"))[0]["content"]
    assert batch["name"] == "two pings" and batch["total_jobs"] == 2 and len(batch["jobs"]) == 2 and batch["allow_failures"] is False
    assert "debug" in (await entries(app, "dump"))[0]["content"]["dump"]


async def test_redis_commands_are_observed(app, client):
    from kitsune.support.redis import RedisManager

    app.make("config").set("database.redis.connections.default", {"host": "127.0.0.1", "port": 56379, "db": 5})
    app.make("redis")._clients.clear()

    async def handler():
        redis = app.make("redis")
        await redis.set("telescope-test", "x" * 300)
        await redis.get("telescope-test")
        await redis.delete("telescope-test")
        return {"ok": 1}

    route("/redis", handler)
    await client.get_json("/redis")
    commands = [e["content"] for e in await entries(app, "redis") if "telescope-test" in e["content"]["command"]]
    assert [c["command"].split(" ")[0] for c in commands] == ["DEL", "GET", "SET"] and commands[0]["connection"] == "default" and all(c["time"] >= 0 for c in commands)
    assert all(len(c["command"]) < 200 for c in commands)                                             # long arguments are trimmed
    await app.make("redis").close()
    assert RedisManager.taps is not None


# ---- configuration, filters, tags, pausing ----------------------------------------------------------------------------------------------------------
async def test_filters_tags_and_the_recording_switches(app, client):
    telescope = app.make("telescope")
    route("/tagged", lambda: "ok")
    telescope.filter(lambda entry: entry.type == "request")
    telescope.tag(lambda entry: ["env:test"] if entry.type == "request" else [])
    await client.get("/tagged")
    kinds = {e["type"] for e in await entries(app)}
    assert kinds == {"request"} and (await entries(app, "request"))[0]["tags"] == ["env:test"]
    telescope._filter = telescope._tag = None
    telescope.recording = False
    await client.get("/tagged")
    assert len(await entries(app, "request")) == 1
    telescope.recording = True
    app.make("config").set("telescope.enabled", False)
    await client.get("/tagged")
    assert len(await entries(app, "request")) == 1
    app.make("config").set("telescope.enabled", True)
    telescope.hide_request_parameters(["Credit_Card"])
    telescope.hide_request_headers(["X-Api-Key"])
    assert "credit_card" in telescope.hidden_parameters and "x-api-key" in telescope.hidden_headers
    assert telescope.record("log", {"x": 1}) is None                                                  # outside a batch nothing is recorded


async def test_individual_watchers_can_be_configured_or_disabled(tmp_path):
    from kitsune.foundation import Application

    app = Application.configure(tmp_path / "w").with_config({"session.driver": "array", "telescope.watchers": {"queries": {"slow": 0}, "logs": {"level": "error"}, "cache": False,
                                                                                                              "commands": {"ignore": ["secret:"]}}}).create()
    app.register("kitsune.telescope.TelescopeServiceProvider")
    telescope = app.make("telescope")
    names = {type(w).__name__ for w in telescope.watchers}
    assert names == {"QueryWatcher", "LogWatcher", "CommandWatcher"}
    token = telescope.begin()
    queries, logs, commands = telescope.watchers
    queries.on_query("SELECT 1", [], 0.5, "main")
    queries.on_query("SELECT * FROM telescope_entries", [], 0.5, "main")
    logs.on_log("info", "too quiet", None)
    logs.on_log("error", "loud enough", {"a": 1})
    from kitsune.telescope import _BATCH

    recorded = _BATCH.get().entries
    assert [e.type for e in recorded] == ["query", "log"] and recorded[0].content["slow"] is True and recorded[0].tags == ["slow"] and recorded[1].content["message"] == "loud enough"
    await commands.on_command("secret:thing", {}, {}, 0, 1.0)
    assert len(_BATCH.get().entries) == 2
    from kitsune.log.manager import Channel
    from kitsune.database.manager import DatabaseManager

    before = (len(Channel.taps._callbacks), len(DatabaseManager.taps._callbacks))
    for watcher in telescope.watchers:
        watcher.unregister()
    assert (len(Channel.taps._callbacks), len(DatabaseManager.taps._callbacks)) == (before[0] - 1, before[1] - 1)
    await telescope.finish(token)


def test_helpers_and_entries():
    assert redact({"A": {"Token": "x", "ok": [{"password": "p", "n": 1}]}}, {"token", "password"}) == {"A": {"Token": HIDDEN, "ok": [{"password": HIDDEN, "n": 1}]}} and redact("plain", {"x"}) == "plain"
    assert trim("short") == "short" and trim("x" * 10, 4) == "xxxx... [6 more characters]" and trim({"a": 1}) == '{"a": 1}'
    entry = IncomingEntry("log", {"m": 1}, ["a"]).tag("a", "b")
    assert entry.tags == ["a", "b"] and len(entry.uuid) == 36 and entry.display_on_index is True
    assert set(ALL_WATCHERS) == {"queries", "exceptions", "logs", "cache", "events", "models", "jobs", "mail", "notifications", "schedule", "gates", "commands", "client_requests", "views",
                                 "redis", "batches", "dumps"}


# ---- storage, dashboard and commands ------------------------------------------------------------------------------------------------------------
async def test_storage_queries_paginate_filter_and_prune(app, client):
    import datetime as dt

    telescope = app.make("telescope")
    storage = telescope.storage()
    token = telescope.begin()
    for i in range(5):
        telescope.record("log", {"message": f"m{i}"}, ["even" if i % 2 == 0 else "odd"], family_hash="fam" if i < 2 else None, display_on_index=i != 4)
    hidden = telescope.record("log", {"message": "detail only"}, display_on_index=False)
    await telescope.finish(token)
    page = await storage.get("log", take=2)
    assert [e["content"]["message"] for e in page] == ["m3", "m2"]
    older = await storage.get("log", before=page[-1]["sequence"], take=10)
    assert [e["content"]["message"] for e in older] == ["m1", "m0"]
    assert [e["content"]["message"] for e in await storage.get("log", tag="even")] == ["m2", "m0"] and await storage.get("log", tag="nonexistent") == []
    assert [e["content"]["message"] for e in await storage.get("log", family_hash="fam")] == ["m1", "m0"]
    assert (await storage.find(hidden.uuid))["content"]["message"] == "detail only" and await storage.find("nope") is None
    batch = await storage.get(None, batch_id=hidden.batch_id)
    assert len(batch) == 6                                                                            # a batch view includes entries hidden from the index
    await storage.monitor(["even", "odd", "even"])
    assert sorted(await storage.monitoring()) == ["even", "odd"]
    await storage.stop_monitoring("odd")
    assert await storage.monitoring() == ["even"]
    assert await storage.prune(dt.datetime.now() - dt.timedelta(hours=1)) == 0
    assert await storage.prune(dt.datetime.now() + dt.timedelta(hours=1)) == 6 and await storage.get("log") == []
    await storage.clear()


async def test_the_dashboard_api(app, client):
    telescope = app.make("telescope")
    (await client.get_json("/telescope/api/entries")).assert_forbidden()
    app.make("config").set("app.env", "local")
    (await client.get_json("/telescope/api/entries")).assert_ok()
    app.make("config").set("app.env", "testing")
    seen = []

    async def allow(user):
        seen.append(user)
        return True

    telescope.auth(allow)
    route("/seen", lambda: "ok")
    await client.get("/seen")
    page = await client.get("/telescope")
    page.assert_ok().assert_see("Telescope").assert_see('const base = "/telescope"')
    assert "innerHTML" not in page.text and "createTextNode" in page.text
    listing = await client.get_json("/telescope/api/entries", params={"type": "request", "take": 500})
    listing.assert_ok()
    entry = listing.json()[0]
    (await client.get_json(f"/telescope/api/entries/{entry['uuid']}")).assert_json({"uuid": entry["uuid"], "type": "request"})
    (await client.get_json("/telescope/api/entries/nope")).assert_not_found()
    (await client.get_json(f"/telescope/api/batches/{entry['batch_id']}")).assert_ok()
    (await client.get_json("/telescope/api/entries", params={"before": entry["sequence"] + 1, "tag": "none"})).assert_json([])
    (await client.get_json("/telescope/api/monitoring")).assert_json([])
    (await client.post_json("/telescope/api/monitoring", {"tag": "t"})).assert_status(201)
    (await client.get_json("/telescope/api/monitoring")).assert_json(["t"])
    (await client.delete_json("/telescope/api/monitoring/t")).assert_status(204)
    (await client.post_json("/telescope/api/toggle-recording")).assert_json({"recording": False})
    assert await telescope.paused() is True
    (await client.post_json("/telescope/api/toggle-recording")).assert_json({"recording": True})
    (await client.delete_json("/telescope/api/entries")).assert_status(204)
    (await client.get_json("/telescope/api/entries")).assert_json([])
    assert len(seen) > 8


async def test_commands(app, client):
    import datetime as dt

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    telescope = app.make("telescope")
    token = telescope.begin()
    telescope.record("log", {"message": "old"})
    await telescope.finish(token)
    assert "0 entries pruned" in (await run("telescope:prune"))[1] and "1 entries pruned" in (await run("telescope:prune", "--hours=-1"))[1]
    token = telescope.begin()
    telescope.record("log", {"message": "again"})
    await telescope.finish(token)
    assert "cleared" in (await run("telescope:clear"))[1] and await entries(app, "log") == []
    assert (await run("telescope:pause"))[0] == 0 and await telescope.paused()
    assert (await run("telescope:resume"))[0] == 0 and not await telescope.paused()


async def test_provider_options(tmp_path):
    from kitsune.foundation import Application
    from kitsune.telescope import TelescopeServiceProvider

    quiet = Application.configure(tmp_path / "quiet").with_config({"session.driver": "array", "telescope.migrations": False, "telescope.path": "/debug/scope/"}).create()
    quiet.register(TelescopeServiceProvider)
    assert quiet.migration_paths == [] and quiet.make("router").url("telescope.index") == "/debug/scope"
    TelescopeServiceProvider.ignore_migrations = True
    try:
        other = Application.configure(tmp_path / "other").with_config({"session.driver": "array"}).create()
        other.register(TelescopeServiceProvider)
        assert other.migration_paths == []
    finally:
        TelescopeServiceProvider.ignore_migrations = False


async def test_edge_cases(app, client):
    from kitsune.http.response import Response
    from kitsune.telescope import _BATCH
    from kitsune.telescope.provider import RecordRequests

    telescope = app.make("telescope")
    token = telescope.begin()
    telescope.filter(lambda entry: False)
    assert telescope.record("log", {"m": 1}) is None                                                  # a filter can veto an entry
    telescope._filter = None
    await telescope.finish(token)                                                                     # an empty batch writes nothing
    assert await entries(app) == []

    class TelescopeThing:
        pass

    model_watcher = next(w for w in telescope.watchers if type(w).__name__ == "ModelWatcher")
    token = telescope.begin()
    model_watcher.on_model("created", TelescopeThing())                                               # Telescope's own models are never recorded
    gate_watcher = next(w for w in telescope.watchers if type(w).__name__ == "GateWatcher")
    gate_watcher.on_check(None, "plain", True, ("a string", 5, User))
    recorded = _BATCH.get().entries
    assert [e.type for e in recorded] == ["gate"] and recorded[0].content["arguments"] == ["'a string'", "5", "User"] and recorded[0].content["user"] is None
    await telescope.finish(token)

    class Request:
        state = type("S", (), {})()

        def path(self):
            return "/failing"

    async def failing(request):
        raise RuntimeError("downstream")

    with pytest.raises(RuntimeError):
        await RecordRequests(app).handle(Request(), failing)
    assert _BATCH.get() is None                                                                       # the batch was closed even though the request blew up

    route("/redirecting", lambda: Response("", 302, {"location": "/elsewhere"}))
    await client.get("/redirecting")
    assert (await entries(app, "request"))[0]["content"]["response"] == ""


async def test_only_the_telescope_that_opened_a_batch_may_fill_it(app, client, tmp_path):
    from kitsune.foundation import Application
    from kitsune.telescope import _BATCH

    other = Application.configure(tmp_path / "other").with_config({"session.driver": "array"}).create()
    other.register("kitsune.telescope.TelescopeServiceProvider")
    token = app.make("telescope").begin()
    assert other.make("telescope").record("log", {"m": 1}) is None                                    # the taps are process-wide: a stale app must not write into this batch
    assert app.make("telescope").record("log", {"m": 2}) is not None and len(_BATCH.get().entries) == 1
    await app.make("telescope").finish(token)
