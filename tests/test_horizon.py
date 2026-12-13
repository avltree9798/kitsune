"""Horizon: metrics from the job lifecycle, supervisors and balancing, the master heartbeat, alerts, the dashboard API and the commands."""
import asyncio
import io
import json
import os
import stat
import sys

import pytest

from kitsune.console.command import Output
from kitsune.horizon import HorizonManager, InProcessSpawner, LongWaitDetected, Master, Supervisor, balance
from kitsune.horizon.metrics import Recorder, job_name, job_tags, minute_of
from kitsune.horizon.supervisor import SubprocessSpawner, TaskHandle
from kitsune.queue import Job, Worker
from app.models.user import User

LOG = []


class Quick(Job):
    def __init__(self, user=None):
        self.user = user

    def tags(self):
        return ["billing", "priority"]

    async def handle(self):
        LOG.append("quick")


class Boom(Job):
    tries = 1

    async def handle(self):
        raise RuntimeError("it broke")


class BrokenTags(Job):
    def tags(self):
        raise RuntimeError("tags blew up")

    async def handle(self):
        LOG.append("broken-tags")


class Slow(Job):
    async def handle(self):
        await asyncio.sleep(0.05)


@pytest.fixture(autouse=True)
def reset(app):
    LOG.clear()
    config = app.make("config")
    config.set("queue.default", "memory")
    config.set("horizon.environments", {"testing": {"supervisor-1": {"connection": "memory", "queue": ["default", "emails"], "balance": "simple", "min_processes": 1, "max_processes": 4}}})
    app.make("horizon")._recorder = None


async def drain(app, queues=None):
    await Worker(app).run("memory", queues, 0.01, stop_when_empty=True)


async def test_the_job_lifecycle_is_recorded_with_runtimes_tags_and_failures(app, client):
    from kitsune.facades import Queue

    user = await User.create({"name": "A", "email": "a@example.com", "password": "x"})
    await Queue.push(Quick(user))
    await Queue.push(Slow())
    await Queue.push(Boom())
    await Queue.push(BrokenTags())
    horizon = app.make("horizon")
    pending = await horizon.recent_jobs(status="pending")
    assert {j["name"] for j in pending} == {"Quick", "Slow", "Boom", "BrokenTags"} and next(j for j in pending if j["name"] == "Quick")["tags"] == ["billing", "priority", f"User:{user.id}"]
    assert next(j for j in pending if j["name"] == "BrokenTags")["tags"] == []                       # a broken tags() never breaks queueing
    await drain(app)
    done = {j["name"]: j for j in await horizon.recent_jobs()}
    assert done["Quick"]["status"] == "completed" and done["Slow"]["runtime_ms"] >= 40 and done["Boom"]["status"] == "failed" and "RuntimeError: it broke" in done["Boom"]["exception"]
    assert [j["name"] for j in await horizon.recent_jobs(status="failed")] == ["Boom"] and {j["name"] for j in await horizon.recent_jobs(tag="billing")} == {"Quick"}
    assert len(await horizon.recent_jobs(limit=2)) == 2 and await horizon.recent_jobs(tag="nonexistent") == []
    stats = await horizon.stats()
    assert stats["jobs_past_hour"] == 4 and stats["failed_jobs"] == 1 and stats["status"] == "inactive" and stats["processes"] == 0 and stats["max_wait_queue"] is None
    series = await horizon.recorder.series("all", 3)
    assert series[-1]["count"] + series[-2]["count"] + series[-3]["count"] == 4 and sum(p["failed"] for p in series) == 1
    assert (await horizon.recorder.series("job:Slow", 1))[0]["avg_ms"] >= 40 and (await horizon.average_runtime("default")) > 0 and await horizon.average_runtime("unused-queue") == 0.0
    metrics = await horizon.metrics("jobs")
    assert set(metrics) == {"Quick", "Slow", "Boom", "BrokenTags"} and set(await horizon.metrics("queues")) == {"default"}
    assert job_name({"job": "pkg.mod:Thing"}) == "Thing" and job_name({}) == "unknown" and job_tags({}) == [] and minute_of(120.0) == 2


async def test_recorder_tolerates_events_for_unknown_jobs_and_trims_the_index(app, client):
    recorder = Recorder(app.make("cache").store(), {"recent": 1, "failed": 2, "metrics": 3, "index": 2})
    assert (recorder.recent_ttl, recorder.failed_ttl, recorder.metrics_ttl, recorder.index_limit) == (60, 120, 180, 2)
    payload = lambda i: {"id": f"id{i}", "job": f"m:J{i}", "queue": "q", "attempts": 1}
    await recorder.completed(payload(0), "memory")                                                   # never seen: ignored
    await recorder.failed(payload(1), "memory", None)                                                  # a failure we did not see start: still recorded
    assert (await recorder.get_job("id1"))["status"] == "failed" and (await recorder.get_job("id1"))["exception"] is None
    await recorder.started(payload(2), "memory")
    await recorder.started(payload(3), "memory")
    await recorder.started(payload(3), "memory")
    assert await recorder.ids("recent") == ["id3", "id2"] and await recorder.get_job("missing") is None
    lock = recorder.cache.lock("horizon:index-lock:recent", 5)
    await lock.acquire()
    await recorder._index("recent", "id9")                                                            # a held lock: the entry is skipped, the worker is not blocked
    await lock.release()
    assert "id9" not in await recorder.ids("recent")


def test_balance_splits_by_mode_and_moves_gradually():
    assert balance({"a": 1, "b": 1, "c": 1}, {}, "simple", 1, 7) == {"a": 3, "b": 2, "c": 2}
    assert balance({}, {}, "auto", 1, 5) == {}
    assert balance({"a": 1, "b": 1}, {}, "auto", 1, 10) == {"a": 1, "b": 1}                           # idle: the minimum
    assert balance({"a": 1, "b": 1}, {"a": 90, "b": 10}, "auto", 1, 11, max_shift=100) == {"a": 9, "b": 2}
    assert balance({"a": 1, "b": 1}, {"a": 90, "b": 10}, "auto", 1, 11, max_shift=2) == {"a": 3, "b": 2}   # at most two steps per call
    assert balance({"a": 8, "b": 1}, {"a": 0, "b": 50}, "auto", 1, 9, max_shift=3) == {"a": 5, "b": 4}
    assert balance({"a": 3, "b": 3}, {"a": 1, "b": 1}, "auto", 2, 6, max_shift=9) == {"a": 3, "b": 3}
    assert sum(balance({"a": 1, "b": 1, "c": 1}, {"a": 1, "b": 1, "c": 1}, "auto", 1, 10, max_shift=99).values()) == 10


class FakeHandle:
    def __init__(self):
        self.running = True
        self.terminated = False

    def alive(self):
        return self.running

    async def terminate(self):
        self.running, self.terminated = False, True


class FakeSpawner:
    def __init__(self):
        self.spawned = []

    async def spawn(self, connection, queues, options):
        handle = FakeHandle()
        self.spawned.append((connection, tuple(queues), handle))
        return handle


async def test_supervisors_scale_pools_replace_dead_workers_and_pause(app, client):
    spawner = FakeSpawner()
    supervisor = Supervisor(app, "s", {"connection": "memory", "queue": "default,emails", "balance": "auto", "min_processes": 1, "max_processes": 6, "balance_max_shift": 2, "balance_cooldown": 10}, spawner)
    assert supervisor.queues == ["default", "emails"] and supervisor.status()["balance"] == "auto"
    assert await supervisor.tick(0) == {"default": 1, "emails": 1}
    spawner.spawned[0][2].running = False                                                              # a worker dies between rebalances
    assert await supervisor.tick(5) == {"default": 1, "emails": 1}                                     # within the cooldown it is only replaced
    for _ in range(40):
        await app.make("queue").push_payload({"id": f"p{_}", "job": "x:Y", "queue": "emails", "attempts": 0}, "memory", "emails")
    horizon = app.make("horizon")
    await horizon.recorder._count("emails", "Y", 1000, False)
    assert await supervisor.tick(20) == {"default": 1, "emails": 3}                                    # load moved to the busy queue, two at a time
    assert await supervisor.tick(40) == {"default": 1, "emails": 5}
    supervisor.paused = True
    assert await supervisor.tick(60) == {"default": 0, "emails": 0}
    supervisor.paused = False
    assert sum((await supervisor.tick(80)).values()) >= 2
    await supervisor.stop()
    assert supervisor.counts() == {"default": 0, "emails": 0}
    simple = Supervisor(app, "simple", {"connection": "memory", "queue": ["a", "b"], "balance": "simple", "max_processes": 4}, spawner)
    assert await simple.tick() == {"a": 1, "b": 1} and await simple.tick() == {"a": 2, "b": 2}
    shared = Supervisor(app, "shared", {"connection": "memory", "queue": ["a", "b"], "balance": False, "processes": 3}, spawner)
    assert await shared.tick() == {"*": 3} and await shared.tick() == {"*": 3} and shared.status()["processes"] == {"*": 3}
    string_false = Supervisor(app, "sf", {"queue": "a", "balance": "false", "max_processes": 2}, spawner)
    assert await string_false.tick() == {"*": 2} and string_false.connection == "memory"
    for s in (simple, shared, string_false):
        await s.stop()


async def test_a_master_runs_supervisors_publishes_heartbeats_and_obeys_signals(app, client):
    from kitsune.facades import Queue

    horizon = app.make("horizon")
    master = Master(app, "testing", InProcessSpawner(app))
    assert master.configure()[0].name == "supervisor-1" and (await horizon.status()) == "inactive"
    for i in range(3):
        await Queue.push(Quick())
    task = asyncio.ensure_future(master.run(0.02))
    for _ in range(100):
        await asyncio.sleep(0.05)
        if LOG.count("quick") == 3 and await horizon.status() == "running":
            break
    assert LOG.count("quick") == 3
    masters = await horizon.masters()
    assert len(masters) == 1 and masters[0]["status"] == "running" and masters[0]["environment"] == "testing" and masters[0]["supervisors"][0]["queues"] == ["default", "emails"]
    stats = await horizon.stats()
    assert stats["status"] == "running" and stats["processes"] >= 2 and stats["queues"] == 2
    workload = await horizon.workload()
    assert {w["queue"] for w in workload} == {"default", "emails"} and all(w["length"] == 0 for w in workload)
    await horizon.pause()
    await asyncio.sleep(0.3)
    assert await horizon.status() == "paused" and (await horizon.stats())["paused"] is True and (await horizon.masters())[0]["supervisors"][0]["paused"] is True
    await horizon.resume()
    await asyncio.sleep(0.2)
    assert await horizon.status() == "running"
    assert await horizon.request_terminate() == 1
    await asyncio.wait_for(task, 5)
    assert master.status == "inactive" and await horizon.masters() == [] and await horizon.master_names() == [] and await horizon.request_terminate() == 0
    assert not await horizon.terminate_requested("nobody")


async def test_environments_without_supervisors_and_wildcards(app, client):
    app.make("config").set("horizon.environments", {"*": {"any": {"queue": ["x"]}}, "production": {}})
    assert [s.name for s in Master(app, "staging").configure()] == ["any"] and [s.name for s in Master(app, "production").configure()] == []
    app.make("config").set("horizon.environments", {})
    assert Master(app, "x").configure() == []
    app.make("config").set("horizon.defaults", {"worker": {"tries": 7}})
    app.make("config").set("horizon.environments", {"x": {"worker": {"queue": ["q"]}}})
    assert Master(app, "x").configure()[0].options["tries"] == 7


async def test_long_waits_raise_one_alert_per_minute(app, client):
    horizon = app.make("horizon")
    app.make("config").set("horizon.waits", {"memory:default": 5})
    app.make("config").set("horizon.environments", {"testing": {"s": {"connection": "memory", "queue": ["default"], "max_processes": 1}}})
    master = Master(app, "testing", FakeSpawner())
    master.configure()
    await master.supervisors[0].tick()
    await master.heartbeat()
    for i in range(30):
        await app.make("queue").push_payload({"id": f"w{i}", "job": "x:Y", "queue": "default", "attempts": 0}, "memory", "default")
    await horizon.recorder._count("default", "Y", 1000, False)
    seen = []
    app.make("events").listen(LongWaitDetected, lambda e: seen.append((e.connection, e.queue, e.seconds)))
    raised = await horizon.check_waits()
    assert len(raised) == 1 and seen == [("memory", "default", 30)]
    assert await horizon.check_waits() == []                                                           # the same alert is not repeated within a minute
    app.make("config").set("horizon.waits", {"memory:default": 100, "memory:other": 1})
    assert await horizon.check_waits() == []
    app.make("config").set("horizon.waits", {})
    assert await horizon.check_waits() == []
    await master.supervisors[0].stop()


async def test_failed_jobs_can_be_listed_retried_and_forgotten(app, client):
    from kitsune.facades import Queue

    await Queue.push(Boom())
    await drain(app)
    horizon = app.make("horizon")
    failed = await horizon.failed_jobs()
    assert len(failed) == 1 and failed[0]["name"] == "Boom" and failed[0]["queue"] == "default" and "RuntimeError" in failed[0]["exception"]
    assert await horizon.retry("nonexistent") is False
    assert await horizon.retry(failed[0]["id"]) is True and await app.make("queue").failed.count() == 0 and await app.make("queue").size() == 1
    assert await horizon.clear() == 1 and await app.make("queue").size() == 0


async def test_the_dashboard_api_is_gated_and_complete(app, client):
    from kitsune.facades import Queue

    (await client.get_json("/horizon/api/stats")).assert_forbidden()                                 # only the local environment is open by default
    app.make("config").set("app.env", "local")
    (await client.get_json("/horizon/api/stats")).assert_ok()
    app.make("config").set("app.env", "testing")
    horizon = app.make("horizon")
    horizon.auth(lambda user: False)
    (await client.get("/horizon")).assert_forbidden()
    seen_users = []

    async def allow(user):
        seen_users.append(user)
        return True

    horizon.auth(allow)
    await Queue.push(Quick())
    await Queue.push(Boom())
    await drain(app)
    page = await client.get("/horizon")
    page.assert_ok().assert_see("Horizon").assert_see('const base = "/horizon"')
    assert "createTextNode" in page.text and "innerHTML" not in page.text                              # job names and exceptions are never injected as HTML
    (await client.get_json("/horizon/api/stats")).assert_ok().assert_json({"jobs_past_hour": 2, "failed_jobs": 1})
    (await client.get_json("/horizon/api/masters")).assert_json([])
    (await client.get_json("/horizon/api/workload")).assert_json([])
    recent = await client.get_json("/horizon/api/jobs/recent", params={"status": "failed", "limit": 5})
    recent.assert_ok()
    job_id = recent.json()[0]["id"]
    (await client.get_json(f"/horizon/api/jobs/{job_id}")).assert_json({"name": "Boom", "status": "failed"})
    (await client.get_json("/horizon/api/jobs/missing")).assert_not_found()
    failed = (await client.get_json("/horizon/api/jobs/failed")).json()
    assert len(failed) == 1
    (await client.post_json(f"/horizon/api/jobs/retry/{failed[0]['id']}")).assert_ok().assert_json({"retried": failed[0]["id"]})
    (await client.post_json("/horizon/api/jobs/retry/missing")).assert_not_found()
    assert (await client.get_json("/horizon/api/metrics/jobs")).json()["Quick"] and (await client.get_json("/horizon/api/metrics/queues", params={"minutes": 5})).json()["default"]
    (await client.get_json("/horizon/api/metrics/nonsense")).assert_not_found()
    (await client.get_json("/horizon/api/monitoring")).assert_json([])
    (await client.post_json("/horizon/api/monitoring", {"tag": "billing"})).assert_status(201)
    (await client.post_json("/horizon/api/monitoring", {"tag": "billing"})).assert_status(201)
    (await client.get_json("/horizon/api/monitoring")).assert_json(["billing"])
    (await client.delete_json("/horizon/api/monitoring/billing")).assert_status(204)
    (await client.get_json("/horizon/api/monitoring")).assert_json([])
    assert len(seen_users) > 5


async def test_commands(app, client):
    from kitsune.facades import Queue

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    code, text = await run("horizon:status")
    assert code == 2 and "inactive" in text and "No master supervisors" in (await run("horizon:list"))[1]
    master = Master(app, "testing", FakeSpawner())
    master.configure()
    await master.supervisors[0].tick()
    await master.heartbeat()
    code, text = await run("horizon:status")
    assert code == 0 and "running" in text
    code, text = await run("horizon:list")
    assert master.name in text and "supervisor" not in text.lower().replace("supervisors", "")
    assert (await run("horizon:pause"))[0] == 0 and "paused" in (await run("horizon:status"))[1]
    assert (await run("horizon:continue"))[0] == 0 and "running" in (await run("horizon:status"))[1]
    code, text = await run("horizon:snapshot")
    assert code == 0 and "Snapshot stored" in text and json.loads(await app.make("horizon").cache.get("horizon:snapshot"))["stats"]["status"] == "running"
    await Queue.push(Quick())
    assert "Deleted 1 job" in (await run("horizon:clear"))[1]
    await Queue.push(Boom())
    await drain(app)
    failed = await app.make("queue").failed.all()
    assert (await run("horizon:forget", "nope"))[0] == 1 and (await run("horizon:forget"))[0] == 1
    assert (await run("horizon:forget", failed[0]["uuid"]))[0] == 0 and await app.make("queue").failed.count() == 0
    await Queue.push(Boom())
    await drain(app)
    assert (await run("horizon:forget", "--all"))[0] == 0 and await app.make("queue").failed.count() == 0
    assert "Sending terminate signal to 1 master" in (await run("horizon:terminate"))[1] and await app.make("horizon").terminate_requested(master.name)
    await master.supervisors[0].stop()


async def test_the_horizon_command_runs_a_master_until_terminated(app, client):
    from kitsune.facades import Queue

    await Queue.push(Quick())

    async def terminate_soon():
        for _ in range(100):
            await asyncio.sleep(0.05)
            if LOG:
                await app.make("horizon").request_terminate()
                return

    out = Output(io.StringIO(), colour=False)
    killer = asyncio.ensure_future(terminate_soon())
    code = await app.make("console").run(["horizon", "--environment=testing", "--in-process", "--interval=0.02"], out)
    await killer
    assert code == 0 and "Horizon started successfully (testing)" in out.stream.getvalue() and LOG == ["quick"]


async def test_spawners_start_real_processes_and_tasks(app, tmp_path, monkeypatch):
    record = tmp_path / "argv.txt"
    script = tmp_path / "shokunin"
    script.write_text(f"import sys, time\nopen({str(record)!r}, 'w').write(' '.join(sys.argv[1:]))\ntime.sleep(30)\n")
    monkeypatch.setattr(app, "base_path", lambda *p: str(tmp_path.joinpath(*p)))
    spawner = SubprocessSpawner(app)
    handle = await spawner.spawn("redis", ["a", "b"], {"sleep": 2, "tries": 5, "max_time": 60})
    for _ in range(100):
        if record.exists() and record.read_text():
            break
        await asyncio.sleep(0.05)
    assert handle.alive() and record.read_text() == "queue:work redis --queue=a,b --sleep=2 --tries=5 --max-time=60"
    await handle.terminate()
    assert not handle.alive()
    await handle.terminate()
    plain = await spawner.spawn("sync", ["q"], {})
    await asyncio.sleep(0.2)
    assert record.read_text() == "queue:work sync --queue=q --sleep=3 --tries=1"
    stubborn = tmp_path / "stubborn.py"
    stubborn.write_text("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen(" + repr(str(tmp_path / "ready")) + ", 'w').write('1')\ntime.sleep(60)\n")
    process = await asyncio.create_subprocess_exec(sys.executable, str(stubborn))
    from kitsune.horizon.supervisor import SubprocessHandle

    sticky = SubprocessHandle(process)
    for _ in range(100):
        if (tmp_path / "ready").exists():
            break
        await asyncio.sleep(0.05)
    import kitsune.horizon.supervisor as supervisor_module

    real_wait_for = asyncio.wait_for

    async def short_wait(awaitable, timeout):
        return await real_wait_for(awaitable, 0.3)

    monkeypatch.setattr(supervisor_module.asyncio, "wait_for", short_wait)
    await sticky.terminate()                                                                           # ignores SIGTERM: it is killed after the grace period
    assert not sticky.alive()
    await plain.terminate()
    task_handle = await InProcessSpawner(app).spawn("memory", ["default"], {"sleep": 0.01})
    assert isinstance(task_handle, TaskHandle) and task_handle.alive()
    await task_handle.terminate()
    assert not task_handle.alive()


async def test_authorisation_defaults_and_manager_plumbing(app, client):
    manager = app.make("horizon")
    assert isinstance(manager, HorizonManager) and await manager.authorised(None) is False
    app.make("config").set("app.env", "local")
    assert await manager.authorised(None) is True
    manager.auth(lambda user: user == "admin")
    assert await manager.authorised("admin") and not await manager.authorised("guest")
    app.make("config").set("horizon.store", "file")
    assert manager.recorder.cache is manager.cache
    assert manager.recorder is manager.recorder


async def test_stale_index_entries_and_idle_masters_are_skipped(app, client):
    manager = app.make("horizon")
    cache = manager.cache
    await cache.forever("horizon:masters", json.dumps(["ghost", "real"]))                           # one master whose heartbeat expired
    await cache.forever("horizon:master:real", json.dumps({"name": "real", "supervisors": [{"queues": ["other"], "processes": {"other": 2}}]}))
    assert [m["name"] for m in await manager.masters()] == ["real"]
    assert await manager.processes("emails") == 0 and await manager.processes("other") == 2         # a master without the queue contributes nothing
    recorder = manager.recorder
    await recorder._index("recent", "vanished")                                                       # an indexed job whose record has expired
    assert await recorder.names("job") == []


async def test_a_master_sleeps_between_ticks_and_configured_defaults_survive(app, tmp_path):
    from kitsune.foundation import Application
    from kitsune.horizon import HorizonServiceProvider

    master = Master(app, "testing", InProcessSpawner(app))
    await master.run(0.01, max_ticks=2)
    assert master.status == "inactive"
    custom = Application.configure(tmp_path / "custom").with_config({"session.driver": "array", "horizon.path": "ops/horizon", "horizon.trim": {"recent": 5}}).create()
    custom.register(HorizonServiceProvider)
    assert custom.make("config").get("horizon.path") == "ops/horizon" and custom.make("config").get("horizon.trim") == {"recent": 5}


async def test_interrupting_the_horizon_command_exits_cleanly(app, client, monkeypatch):
    async def interrupted(self, interval=1.0, max_ticks=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(Master, "run", interrupted)
    out = Output(io.StringIO(), colour=False)
    assert await app.make("console").run(["horizon", "--environment=testing", "--in-process"], out) == 0
