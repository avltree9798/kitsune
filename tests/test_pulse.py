"""Pulse: aggregation storage, the manager, every recorder, ingest through Redis, the dashboard API and the commands."""
import asyncio
import io
import json
import time

import pytest

from kitsune.console.command import Output
from kitsune.facades import Cache, Http, Log, Route
from kitsune.pulse import Pulse, seconds
from kitsune.pulse.recorders import SystemReader, cpu_from_proc_stat, grouped, matches, memory_from_meminfo, memory_from_vm_stat, slug
from kitsune.pulse.storage import Entry, Value, key_hash, period_for
from kitsune.queue import Job, Worker
from app.models.user import User

NOW = 1_800_000_000
LOG = []


class Pinged(Job):
    async def handle(self):
        LOG.append("pinged")


class Sleepy(Job):
    async def handle(self):
        await asyncio.sleep(0.02)


class Exploding(Job):
    tries = 1

    async def handle(self):
        raise RuntimeError("job blew up")


@pytest.fixture(autouse=True)
def reset(app):
    LOG.clear()
    pulse = app.make("pulse")
    pulse._filters.clear()
    pulse._auth = pulse._user_resolver = None
    pulse.recording = True
    pulse.failures.clear()
    app.make("config").set("queue.default", "memory")
    app.make("config").set("pulse.ingest.driver", "storage")


def route(path, handler):
    Route.get(path, handler).middleware("web")


async def run(app, *argv):
    out = Output(io.StringIO(), colour=False)
    return await app.make("console").run(list(argv), out), out.stream.getvalue()


# ---- storage ---------------------------------------------------------------------------------------------------------------------------------------
async def test_entries_aggregate_into_every_period(app, client):
    storage = app.make("pulse").storage()
    await storage.store([Entry("slow_request", '["GET","/a","x"]', 300, NOW).count().max().min().sum().avg(),
                         Entry("slow_request", '["GET","/a","x"]', 100, NOW + 5).count().max().min().sum().avg(),
                         Entry("slow_request", '["GET","/a","x"]', 500, NOW + 3600).count().max().min().sum().avg(),
                         Entry("slow_request", '["GET","/b","y"]', 50, NOW + 1).count().max().only_buckets()], [])
    rows = await storage.aggregate("slow_request", ["count", "max", "min", "sum", "avg"], 1440, "count", "desc", now=NOW + 3600)
    a = next(r for r in rows if "/a" in r["key"])
    assert (a["count"], a["max"], a["min"], a["sum"]) == (3, 500, 100, 900) and a["avg"] == pytest.approx(300)
    assert [r["key"] for r in rows][0] == a["key"] and len(rows) == 2
    assert [e["value"] for e in await storage.entries("slow_request")] == [500, 100, 300]             # raw rows keep their values, newest first
    narrow = await storage.aggregate("slow_request", "count", 60, "count", now=NOW + 3600 + 60)
    assert [r["count"] for r in narrow] == [1]                                                        # the hour window only sees the last bucket
    ascending = await storage.aggregate("slow_request", ["count", "sum"], 1440, "count", "asc", now=NOW + 3600)
    assert [r["count"] for r in ascending] == [1, 3] and ascending[1]["sum"] == 900 and ascending[0]["sum"] is None
    assert await storage.aggregate("slow_request", "count", 1440, "count", limit=1, now=NOW + 3600) == [{"key": a["key"], "count": 3}]
    assert await storage.aggregate_total(["slow_request", "nothing"], "count", 1440, NOW + 3600) == 4


async def test_sampled_entries_are_scaled_and_values_replaced(app, client):
    storage = app.make("pulse").storage()
    await storage.store([Entry("user_request", "7", None, NOW).count().sampled(0.25), Entry("user_request", "7", 10, NOW).sum().sampled(0.5), Entry("x", "k", 1, NOW).count().sampled(2)],
                        [Value("system", "web-1", json.dumps({"cpu": 10}), NOW), Value("system", "web-1", json.dumps({"cpu": 20}), NOW + 10), Value("note", "n", "plain", NOW)])
    row = (await storage.aggregate("user_request", ["count", "sum"], 60, now=NOW))[0]
    assert row["count"] == 4 and row["sum"] == 20                                                      # one in four sampled: count as four
    assert (await storage.aggregate("x", "count", 60, now=NOW))[0]["count"] == 1                       # an absurd rate is ignored
    assert await storage.values("system") == [{"key": "web-1", "timestamp": NOW + 10, "value": {"cpu": 20}}]
    assert (await storage.values("note", ["n"]))[0]["value"] == "plain" and await storage.values("note", ["other"]) == [] and await storage.values("note", []) == []


async def test_series_fill_empty_buckets_and_follow_the_aggregate(app, client):
    storage = app.make("pulse").storage()
    await storage.store([Entry("cpu", "web", 20, NOW).avg().max().min(), Entry("cpu", "web", 60, NOW + 1).avg().max().min(), Entry("cpu", "db", 90, NOW).avg().max().min(),
                         Entry("queued", "x", None, NOW).count()], [])
    avg = (await storage.series("cpu", "avg", 60, "web", NOW + 30))["cpu"]
    assert len(avg) >= 60 and avg[-1]["value"] == pytest.approx(40) and avg[0]["value"] == 0
    assert (await storage.series("cpu", "max", 60, None, NOW + 30))["cpu"][-1]["value"] == 90
    assert (await storage.series("cpu", "min", 60, None, NOW + 30))["cpu"][-1]["value"] == 20
    both = await storage.series(["queued", "cpu"], "count", 60, None, NOW + 30)
    assert both["queued"][-1]["value"] == 1 and set(both) == {"queued", "cpu"}
    assert period_for(1) == 60 and period_for(100) == 360 and period_for(10 ** 6) == 10080
    assert key_hash("a") == key_hash("a") != key_hash("b")


async def test_concurrent_writers_add_to_the_same_buckets_and_trim_and_purge_clean_up(app, client):
    storage = app.make("pulse").storage()
    await asyncio.gather(*[storage.store([Entry("race", "k", n, NOW).count().sum().max().min().avg()], [Value("race", "k", f"v{n}", NOW + n)]) for n in range(1, 21)])
    row = (await storage.aggregate("race", ["count", "sum", "max", "min", "avg"], 60, now=NOW))[0]
    assert (row["count"], row["sum"], row["max"], row["min"]) == (20, 210, 20, 1) and row["avg"] == pytest.approx(10.5)
    assert len(await storage.values("race")) == 1
    removed = await storage.trim(7 * 86400, now=NOW + 30 * 86400)
    assert removed > 0 and await storage.entries("race") == []
    await storage.store([Entry("keep", "k", 1, NOW).count()], [Value("keep", "k", "v", NOW)])
    await storage.purge()
    assert await storage.aggregate("keep", "count", 60, now=NOW) == [] and await storage.values("keep") == []


# ---- the manager -----------------------------------------------------------------------------------------------------------------------------
async def test_the_manager_buffers_filters_and_digests(app, client):
    pulse = app.make("pulse")
    pulse.filter(lambda e: e.type != "dropped")
    pulse.record("kept", "a", 1).count()
    pulse.record("dropped", "b", 1).count()
    pulse.set("state", "s", {"a": 1})
    pulse.set("state", "t", "text")
    assert await pulse.digest() == 3
    assert await pulse.digest() == 0                                                                   # nothing left to hand over
    assert [r["key"] for r in await pulse.storage().aggregate("kept", "count", 60)] == ["a"] and await pulse.storage().aggregate("dropped", "count", 60) == []
    with pulse.ignore():
        assert pulse.record("kept", "ignored", 1).count().key == "ignored"                              # chaining still works
        pulse.set("state", "ignored", 1)
        pulse.lazy(lambda: pulse.record("kept", "lazy-ignored").count())
    pulse.recording = False
    pulse.record("kept", "paused").count()
    pulse.recording = True
    app.make("config").set("pulse.enabled", False)
    assert pulse.record("kept", "off").count() and not pulse.enabled()
    app.make("config").set("pulse.enabled", True)
    assert await pulse.digest() == 0
    assert seconds(90) == 90 and seconds("7 days") == 604800 and seconds("2 Hours") == 7200 and seconds("1 week") == 604800
    with pytest.raises(ValueError):
        seconds("soon")


async def test_lazy_callbacks_failures_and_buffers_owned_by_other_apps(app, client, tmp_path):
    from kitsune.foundation import Application

    pulse = app.make("pulse")
    seen = []

    async def later():
        seen.append("async")
        pulse.record("lazy", "async").count()

    pulse.lazy(later)
    pulse.lazy(lambda: pulse.record("lazy", "sync").count())
    pulse.lazy(lambda: 1 / 0)
    assert await pulse.digest() == 2 and sorted(r["key"] for r in await pulse.storage().aggregate("lazy", "count", 60)) == ["async", "sync"]
    assert pulse.failures[-1].startswith("lazy:")
    original = pulse.ingest

    async def broken(entries, values):
        raise RuntimeError("database is down")

    pulse.ingest = broken
    pulse.record("never", "stored").count()
    assert await pulse.digest() == 0 and pulse.failures[-1] == "database is down"                       # monitoring never takes the application down
    pulse.ingest = original
    other = Application.configure(tmp_path / "other").with_config({"session.driver": "array"}).create()
    other.register("kitsune.pulse.PulseServiceProvider")
    token = pulse.begin()
    other.make("pulse").record("foreign", "x").count()                                                  # a stale app's taps must not fill this app's buffer
    pulse.record("own", "x").count()
    assert [e.type for e in pulse.current().entries] == ["own"]
    assert await pulse.finish(token) == 1
    pulse.begin()
    pulse.record("own", "again").count()
    assert await pulse.finish() == 1                                                                    # finishing without a token still hands the buffer over
    assert await pulse.digest(None) == 0


async def test_users_are_resolved_from_the_configured_model_or_a_custom_resolver(app, client):
    pulse = app.make("pulse")
    first = await User.create({"name": "Ada", "email": "ada@example.com", "password": "x"})
    assert await pulse.resolve_users([]) == []
    rows = await pulse.resolve_users([first.id, 999])
    assert rows == [{"id": first.id, "name": "Ada", "extra": "ada@example.com"}, {"id": 999, "name": "999", "extra": ""}]
    app.make("config").set("auth.providers.users.model", None)
    assert await pulse.resolve_users([1]) == [{"id": 1, "name": "1", "extra": ""}]
    pulse.users(lambda ids: [{"id": i, "name": f"user {i}", "extra": ""} for i in ids])
    assert (await pulse.resolve_users([3]))[0]["name"] == "user 3"

    async def resolver(ids):
        return [{"id": i, "name": "async", "extra": ""} for i in ids]

    pulse.users(resolver)
    assert (await pulse.resolve_users([3]))[0]["name"] == "async"


async def test_authorisation_defaults_to_local_and_can_be_customised(app, client):
    pulse = app.make("pulse")
    assert await pulse.authorised(None) is False
    app.make("config").set("app.env", "local")
    assert await pulse.authorised(None) is True
    pulse.auth(lambda user: user == "admin")
    assert await pulse.authorised("admin") and not await pulse.authorised("guest")

    async def gate(user):
        return True

    pulse.auth(gate)
    assert await pulse.authorised(None)


# ---- redis ingest ----------------------------------------------------------------------------------------------------------------------------
async def test_the_redis_driver_queues_entries_and_the_worker_writes_them(app, client):
    pulse = app.make("pulse")
    config = app.make("config")
    config.set("database.redis.connections.default", {"host": "127.0.0.1", "port": 56379, "db": 6})
    config.set("pulse.ingest.driver", "redis")
    config.set("pulse.ingest.redis.stream", "kitsune:pulse-test")
    config.set("pulse.ingest.redis.chunk", 2)
    app.make("redis")._clients.clear()
    redis = app.make("redis").connection("default")
    await redis.delete("kitsune:pulse-test")
    try:
        for i in range(3):
            pulse.record("streamed", f"k{i}", i, NOW).count().max().sampled(0.5)
            pulse.set("streamed-state", f"k{i}", {"i": i}, NOW)
            assert await pulse.digest() == 2
        assert await redis.xlen("kitsune:pulse-test") == 3 and await pulse.storage().aggregate("streamed", "count", 60, now=NOW) == []
        assert await pulse.work(stop_when_empty=True) == 6
        assert await redis.xlen("kitsune:pulse-test") == 0
        rows = await pulse.storage().aggregate("streamed", ["count", "max"], 60, "max", now=NOW)
        assert [(r["key"], r["count"], r["max"]) for r in rows] == [("k2", 2, 2), ("k1", 2, 1), ("k0", 2, 0)]
        assert len(await pulse.storage().values("streamed-state")) == 3
        pulse.record("streamed", "again", 1, NOW).count()
        await pulse.digest()
        stops = []

        async def stop_after_one_read():
            stops.append(1)
            return len(stops) > 2

        assert await pulse.work(False, 10, stop_after_one_read) == 1                                    # blocking reads: it stops when asked, and waits when the stream is empty
    finally:
        await redis.delete("kitsune:pulse-test")
        await app.make("redis").close()


# ---- recorders -------------------------------------------------------------------------------------------------------------------------------
async def test_slow_and_user_requests(app, client):
    config = app.make("config")
    config.set("pulse.recorders.slow_requests", {"threshold": {"^/fast": 100000, "default": 0}, "ignore": ["^/muted"]})
    config.set("pulse.recorders.user_requests", {"threshold": 0, "ignore": ["^/muted"]})
    app.make("pulse").register_recorders()
    user = await User.create({"name": "Req", "email": "req@example.com", "password": "x"})

    async def named():
        return {"ok": 1}

    route("/slow", named)
    route("/fast", lambda: "ok")
    route("/muted", lambda: "ok")
    await client.get_json("/slow")
    client.acting_as(user)
    await client.get_json("/slow")
    await client.get("/fast")
    await client.get("/muted")
    await client.get("/pulse/api/cards/queues")                                                         # the dashboard is never recorded
    pulse = app.make("pulse")
    slow = await pulse.storage().aggregate("slow_request", ["count", "max"], 60, "count")
    keys = [json.loads(r["key"]) for r in slow]
    assert ["GET", "/slow", "test_slow_and_user_requests.<locals>.named"] in keys and all(k[1] not in ("/fast", "/muted") and not k[1].startswith("/pulse") for k in keys)
    slow_users = await pulse.storage().aggregate("slow_user_request", "count", 60)
    assert [r["key"] for r in slow_users] == [str(user.id)] and slow_users[0]["count"] == 2             # /slow and /fast; /muted is ignored
    requests = await pulse.storage().aggregate("user_request", "count", 60)
    assert requests[0]["key"] == str(user.id) and requests[0]["count"] == 3                              # every request of a signed-in user counts as use
    assert pulse.recorders[0].threshold("/other", 5) == 0


async def test_sampling_skips_entries_and_scales_counts(app, client):
    config = app.make("config")
    config.set("pulse.recorders.slow_requests", {"threshold": 0, "sample_rate": 0.5})
    pulse = app.make("pulse")
    pulse.register_recorders()
    recorder = next(r for r in pulse.recorders if r.name == "slow_requests")
    route("/sampled", lambda: "ok")
    recorder.random = lambda: 0.9
    await client.get("/sampled")
    assert await pulse.storage().aggregate("slow_request", "count", 60) == []
    recorder.random = lambda: 0.1
    await client.get("/sampled")
    assert (await pulse.storage().aggregate("slow_request", "count", 60))[0]["count"] == 2


async def test_slow_queries_are_normalised_located_and_filtered(app, client):
    from app.models.post import Post

    app.make("config").set("pulse.recorders.slow_queries", {"threshold": {"(?i)^select \\* from [`\"]?posts": 0, "default": 100000}, "location": True})
    pulse = app.make("pulse")
    pulse.register_recorders()

    async def handler():
        await Post.where_in("id", [1, 2, 3]).get()
        await app.make("db").connection().fetch_all("SELECT 1 AS one")                                    # below the threshold
        return {"ok": 1}

    route("/queries", handler)
    await client.get_json("/queries")
    rows = await pulse.storage().aggregate("slow_query", ["count", "max"], 60, "count")
    sql, location = json.loads(rows[0]["key"])
    assert "IN (...)" in sql.upper() and "?" not in sql and "%s" not in sql and len(rows) == 1 and location.rsplit(":", 1)[0].endswith("tests/test_pulse.py")
    recorder = next(r for r in pulse.recorders if r.name == "slow_queries")
    recorder.options.update({"threshold": 0, "location": False, "ignore": ["^posts$"]})
    recorder.on_query("SELECT * FROM posts WHERE id = ?", [1], 5, "main")                               # an ignored table
    recorder.on_query("SELECT * FROM pulse_values", [], 5, "main")
    recorder.options.pop("ignore")
    recorder.on_query("SELECT * FROM pulse_values", [], 5, "main")                                       # Pulse never records its own tables
    recorder.on_query("SELECT 1", [], 5, "main")
    assert recorder._table("select 1") == "" and recorder._table("UPDATE users SET a = 1") == "users"
    assert [json.loads(e.key) for e in pulse.current().entries][-1] == ["SELECT 1", None]


async def test_slow_jobs_and_queue_throughput(app, client):
    from kitsune.facades import Queue

    config = app.make("config")
    config.set("pulse.recorders.slow_jobs", {"threshold": {"Sleepy": 5, "default": 100000}, "ignore": ["Muted"]})
    pulse = app.make("pulse")
    pulse.register_recorders()
    user = await User.create({"name": "Q", "email": "q@example.com", "password": "x"})
    client.acting_as(user)

    async def handler():
        await Queue.push(Pinged())
        await Queue.push(Sleepy())
        return {"queued": 1}

    route("/dispatch", handler)
    await client.get_json("/dispatch")
    await Queue.push(Exploding())
    await Worker(app).run("memory", None, 0.01, stop_when_empty=True)
    await pulse.digest()
    jobs = await pulse.storage().aggregate("slow_job", ["count", "max"], 60)
    assert [r["key"] for r in jobs] == ["Sleepy"] and jobs[0]["max"] >= 5
    totals = {t: await pulse.storage().aggregate_total(t, "count", 60) for t in ("queued", "processing", "processed", "failed")}
    assert totals == {"queued": 3, "processing": 3, "processed": 2, "failed": 1}
    assert (await pulse.storage().aggregate("queued", "count", 60))[0]["key"] == "memory:default"
    assert (await pulse.storage().aggregate("user_job", "count", 60))[0]["count"] == 2                   # only jobs dispatched by a user's request are credited
    recorder = next(r for r in pulse.recorders if r.name == "slow_jobs")
    from kitsune.queue.events import JobFailed

    recorder.on_finished(JobFailed("memory", {"id": "never-started", "job": "x:Late"}))                  # a job we never saw start is ignored


async def test_slow_outgoing_requests_are_grouped(app, client):
    app.make("config").set("pulse.recorders.slow_outgoing_requests", {"threshold": 0, "groups": {r"/repos/[^/]+/[^/]+": "/repos/*/*"}, "ignore": ["ignored\\.test"]})
    pulse = app.make("pulse")
    pulse.register_recorders()

    async def handler():
        Http.fake({"*": Http.response({"ok": True}, 200)})
        await Http.get("https://api.example.test/repos/a/b")
        await Http.get("https://api.example.test/repos/c/d")
        await Http.get("https://ignored.test/x")
        return {"ok": 1}

    route("/outgoing", handler)
    await client.get_json("/outgoing")
    rows = await pulse.storage().aggregate("slow_outgoing_request", ["count", "max"], 60)
    assert [(json.loads(r["key"]), r["count"]) for r in rows] == [(["GET", "https://api.example.test/repos/*/*"], 2)]


async def test_exceptions_cache_and_the_sampled_recorders(app, client):
    config = app.make("config")
    config.set("pulse.recorders.exceptions", {"ignore": ["builtins.KeyError"], "location": True})
    config.set("pulse.recorders.cache_interactions", {"groups": {"^user:\\d+:": "user:*:"}, "ignore": ["^hidden:"]})
    pulse = app.make("pulse")
    pulse.register_recorders()

    def boom():
        raise ValueError("kaboom")

    def quiet():
        raise KeyError("ignored")

    async def cached():
        await Cache.put("user:1:profile", 1, 60)
        await Cache.get("user:1:profile")
        await Cache.get("user:2:profile")
        await Cache.get("hidden:thing")
        await Cache.get("plain-miss")
        return {"ok": 1}

    route("/boom", boom)
    route("/quiet", quiet)
    route("/cached", cached)
    await client.get_json("/boom")
    await client.get_json("/boom")
    await client.get_json("/quiet")
    await client.get_json("/cached")
    rows = await pulse.storage().aggregate("exception", ["count", "max"], 60)
    assert len(rows) == 1 and json.loads(rows[0]["key"])[0] == "builtins.ValueError" and json.loads(rows[0]["key"])[1].rsplit(":", 1)[0].endswith("tests/test_pulse.py") and rows[0]["count"] == 2
    assert rows[0]["max"] > time.time() - 60
    hits, misses = await pulse.storage().aggregate("cache_hit", "count", 60), await pulse.storage().aggregate("cache_miss", "count", 60)
    assert [(r["key"], r["count"]) for r in hits] == [("user:*:profile", 1)] and sorted(r["key"] for r in misses) == ["plain-miss", "user:*:profile"]
    recorder = next(r for r in pulse.recorders if r.name == "exceptions")
    recorder.options["location"] = False
    recorder.on_exception(RuntimeError("no traceback"))
    assert json.loads(pulse.current().entries[-1].key) == ["builtins.RuntimeError", None]
    assert slug("My Server #1") == "my-server-1" and slug("!!!") == "server"
    assert matches(["^a"], "abc") and not matches([], "abc") and grouped({"x(\\d)": "y"}, "x1") == "y" and grouped({}, "z") == "z"


# ---- servers ---------------------------------------------------------------------------------------------------------------------------------
PROC_BEFORE = "cpu  100 0 100 800 0 0 0 0 0 0\ncpu0 1 1 1 1 1 1 1 1 1 1\n"
PROC_AFTER = "cpu  150 0 150 900 0 0 0 0 0 0\n"
MEMINFO = "MemTotal:       16384000 kB\nMemFree:         1000000 kB\nMemAvailable:    8192000 kB\nBuffers: 1 kB\nBroken line\n"
VM_STAT = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               1000.
Pages inactive:                           2000.
Pages speculative:                        500.
"""


def test_system_parsers():
    assert cpu_from_proc_stat(PROC_BEFORE, PROC_AFTER) == 50 and cpu_from_proc_stat(PROC_BEFORE, PROC_BEFORE) is None and cpu_from_proc_stat("nothing", PROC_AFTER) is None
    assert cpu_from_proc_stat("cpu  1 1 1 1", "cpu  1 1 1 9") == 0                                       # short lines (no iowait column) still parse
    assert memory_from_meminfo(MEMINFO) == ((16384000 - 8192000) // 1024, 16384000 // 1024) and memory_from_meminfo("MemTotal: 1024 kB\nMemFree: 512 kB\n") == (0, 1)
    assert memory_from_vm_stat(16_000_000_000, VM_STAT) == ((16_000_000_000 - 3500 * 16384) // 1_000_000, 16_000)
    assert memory_from_vm_stat(8_000_000, "Pages free: 10.\n") == ((8_000_000 - 10 * 4096) // 1_000_000, 8)


def test_the_system_reader_reads_files_commands_and_disks(tmp_path):
    reader = SystemReader()
    (tmp_path / "f").write_text("hello")
    assert reader.read_file(str(tmp_path / "f")) == "hello" and reader.read_file(str(tmp_path / "nope")) is None
    assert reader.run("echo", "hi").strip() == "hi" and reader.run("definitely-not-a-command") is None and reader.run("false") is None
    assert reader.cpu_count() >= 1 and reader.load_average() >= 0
    reader.sleep(0)
    usage = reader.storage([str(tmp_path), str(tmp_path / "missing")])
    assert [u["directory"] for u in usage] == [str(tmp_path)] and usage[0]["total"] > 0
    assert 0 <= reader.cpu() <= 100 and reader.memory()[1] >= 0


def test_the_system_reader_falls_back_between_platforms():
    class Linux(SystemReader):
        files = {"/proc/stat": PROC_BEFORE, "/proc/meminfo": MEMINFO}

        def read_file(self, path):
            if path == "/proc/stat" and self.files["/proc/stat"] is PROC_BEFORE and getattr(self, "second", False):
                return PROC_AFTER
            self.second = path == "/proc/stat"
            return self.files.get(path)

        def sleep(self, seconds):
            pass

    assert Linux().cpu() == 50 and Linux().memory() == (8000, 16000)

    class Flat(SystemReader):
        def read_file(self, path):
            return PROC_BEFORE if path == "/proc/stat" else None

        def sleep(self, seconds):
            pass

        def load_average(self):
            return 2.0

        def cpu_count(self):
            return 4

        def run(self, *command):
            return {"sysctl": "16000000000\n", "vm_stat": VM_STAT}.get(command[0])

    assert Flat().cpu() == 50 and Flat().memory()[1] == 16000                                           # no change in /proc/stat: the load average decides; macOS memory from vm_stat

    class NoProc(Flat):
        def read_file(self, path):
            return None                                                                                 # no /proc at all (macOS): the load average decides

    assert NoProc().cpu() == 50

    class Bare(Flat):
        def run(self, *command):
            return None

    assert Bare().memory() == (0, 0)


async def test_the_servers_recorder_stores_state_and_series(app, client):
    app.make("config").set("pulse.recorders.servers", {"server_name": "Web One", "directories": ["/"]})
    pulse = app.make("pulse")
    pulse.register_recorders()
    servers = next(r for r in pulse.recorders if r.name == "servers")

    class Fixed(SystemReader):
        def cpu(self):
            return 42

        def memory(self):
            return 2048, 4096

        def storage(self, directories):
            return [{"directory": d, "total": 100, "used": 40} for d in directories]

    servers.reader = Fixed()
    assert servers.record() == "web-one"
    await pulse.digest()
    system = (await pulse.storage().values("system"))[0]
    assert system["key"] == "web-one" and system["value"] == {"name": "Web One", "cpu": 42, "memory_used": 2048, "memory_total": 4096, "storage": [{"directory": "/", "total": 100, "used": 40}]}
    assert (await pulse.storage().series("cpu", "avg", 60, "web-one"))["cpu"][-1]["value"] == 42
    app.make("config").set("pulse.recorders.servers", {})
    pulse.register_recorders()
    assert next(r for r in pulse.recorders if r.name == "servers").options == {}                        # an empty dict enables a recorder with its defaults
    app.make("config").set("pulse.recorders.servers", False)
    pulse.register_recorders()
    assert not any(r.name == "servers" for r in pulse.recorders)


# ---- dashboard and commands ------------------------------------------------------------------------------------------------------------------
async def seed(app):
    storage = app.make("pulse").storage()
    now = int(time.time())
    user = await User.create({"name": "Ada", "email": "ada@example.com", "password": "x"})
    await storage.store([Entry("user_request", str(user.id), None, now).count().only_buckets(), Entry("slow_user_request", str(user.id), None, now).count().only_buckets(),
                         Entry("user_job", str(user.id), None, now).count().only_buckets(),
                         Entry("queued", "memory:default", None, now).count(), Entry("processed", "memory:default", None, now).count(),
                         Entry("cache_hit", "a", None, now).count(), Entry("cache_hit", "a", None, now).count(), Entry("cache_miss", "a", None, now).count(), Entry("cache_miss", "b", None, now).count(),
                         Entry("slow_query", json.dumps(["SELECT 1", "app/x.py:3"]), 1200, now).max().count(), Entry("slow_query", "not json", 1500, now).max().count(),
                         Entry("exception", json.dumps(["builtins.ValueError", "app/y.py:9"]), now, now).max().count(),
                         Entry("slow_request", json.dumps(["GET", "/slow", "Controller@index"]), 2000, now).max().count(),
                         Entry("slow_job", "App\\Jobs\\Big", 3000, now).max().count(),
                         Entry("slow_outgoing_request", json.dumps(["POST", "https://x.test/y"]), 1800, now).max().count(),
                         Entry("cpu", "web-1", 30, now).avg(), Entry("memory", "web-1", 1000, now).avg()],
                        [Value("system", "web-1", json.dumps({"name": "Web 1", "cpu": 30, "memory_used": 1000, "memory_total": 4000, "storage": [{"directory": "/", "total": 10, "used": 5}]}), now),
                         Value("system", "odd", "not an object", now)])
    return user


async def test_the_dashboard_is_gated_and_every_card_has_data(app, client):
    (await client.get_json("/pulse/api/cards/queues")).assert_forbidden()
    app.make("config").set("app.env", "local")
    user = await seed(app)
    page = await client.get("/pulse")
    page.assert_ok().assert_see("Pulse")
    assert "innerHTML" not in page.text and "createElementNS" in page.text and '"1_hour": 60' in page.text
    servers = (await client.get_json("/pulse/api/cards/servers", params={"interval": "24_hours"})).json()
    assert servers["interval"] == 1440 and [s["slug"] for s in servers["servers"]] == ["odd", "web-1"]
    web = servers["servers"][1]
    assert web["name"] == "Web 1" and web["cpu"] == 30 and web["series"]["cpu"][-1]["value"] == 30 and web["series"]["memory"][-1]["value"] == 1000
    for kind, count in (("requests", 1), ("slow_requests", 1), ("jobs", 1)):
        usage = (await client.get_json("/pulse/api/cards/usage", params={"kind": kind})).json()
        assert usage["users"] == [{"id": str(user.id), "name": "Ada", "extra": "ada@example.com", "count": count}] or usage["users"][0]["count"] == count
    queues = (await client.get_json("/pulse/api/cards/queues")).json()
    assert queues["totals"] == {"queued": 1, "processing": 0, "processed": 1, "failed": 0} and queues["series"]["queued"][-1]["value"] == 1
    cache = (await client.get_json("/pulse/api/cards/cache")).json()
    assert (cache["hits"], cache["misses"], round(cache["rate"], 2)) == (2, 2, 0.5) and cache["keys"][0] == {"key": "a", "hits": 2, "misses": 1, "rate": 2 / 3}
    assert cache["keys"][1]["misses"] == 1 and cache["keys"][1]["hits"] == 0 and cache["keys"][1]["rate"] == 0
    queries = (await client.get_json("/pulse/api/cards/slow_queries", params={"order": "count"})).json()["queries"]
    assert {"sql": "SELECT 1", "location": "app/x.py:3", "count": 1, "slowest": 1200} in queries and {"sql": "not json", "location": None, "count": 1, "slowest": 1500} in queries
    assert (await client.get_json("/pulse/api/cards/slow_queries")).json()["queries"][0]["slowest"] == 1500                       # slowest first by default
    exceptions = (await client.get_json("/pulse/api/cards/exceptions")).json()["exceptions"]
    assert exceptions[0]["class"] == "builtins.ValueError" and exceptions[0]["location"] == "app/y.py:9" and exceptions[0]["count"] == 1
    assert (await client.get_json("/pulse/api/cards/slow_requests")).json()["requests"] == [{"method": "GET", "uri": "/slow", "action": "Controller@index", "count": 1, "slowest": 2000}]
    assert (await client.get_json("/pulse/api/cards/slow_jobs")).json()["jobs"] == [{"job": "App\\Jobs\\Big", "count": 1, "slowest": 3000}]
    assert (await client.get_json("/pulse/api/cards/slow_outgoing_requests")).json()["requests"] == [{"method": "POST", "uri": "https://x.test/y", "count": 1, "slowest": 1800}]
    (await client.get_json("/pulse/api/cards/nonsense")).assert_not_found()
    (await client.get_json("/pulse/api/cards/queues", params={"interval": "forever"})).assert_status(422)
    (await client.get_json("/pulse/api/cards/usage", params={"kind": "nope"})).assert_status(422)
    (await client.get_json("/pulse/api/cards/slow_jobs", params={"order": "nope"})).assert_status(422)
    app.make("pulse").auth(lambda user: False)
    (await client.get("/pulse")).assert_forbidden()


async def test_empty_cards_render_without_data(app, client):
    app.make("config").set("app.env", "local")
    for card in ("servers", "queues", "cache", "slow_queries", "exceptions", "slow_requests", "slow_jobs", "slow_outgoing_requests", "usage"):
        (await client.get_json(f"/pulse/api/cards/{card}")).assert_ok()
    cache = (await client.get_json("/pulse/api/cards/cache")).json()
    assert cache["rate"] is None and cache["keys"] == []
    assert (await client.get_json("/pulse/api/cards/servers")).json() == {"servers": [], "interval": 60}


async def test_commands(app, client):
    pulse = app.make("pulse")
    config = app.make("config")
    code, out = await run(app, "pulse:check", "--once")
    assert code == 0 and "Recorded" in out and len(await pulse.storage().values("system")) == 1
    code, out = await run(app, "pulse:restart")
    assert code == 0 and "restart signal" in out
    assert float(await app.make("cache").store().get("pulse:restart")) > time.time() - 5
    await pulse.storage().store([Entry("old", "k", 1, 1000).count(), Entry("new", "k", 1, int(time.time())).count()], [Value("old", "k", "v", 1000)])
    code, out = await run(app, "pulse:purge")
    assert code == 0 and "rows purged" in out and await pulse.storage().entries("old") == [] and await pulse.storage().aggregate("new", "count", 60) != []
    code, out = await run(app, "pulse:clear")
    assert code == 0 and "cleared" in out and await pulse.storage().aggregate("new", "count", 60) == []
    config.set("pulse.recorders.servers", False)
    pulse.register_recorders()
    code, out = await run(app, "pulse:check", "--once")
    assert code == 1 and "servers" in out


async def test_pulse_check_stops_when_restarted(app, client):
    async def restart_soon():
        await asyncio.sleep(0.3)                                                                        # several checks happen before the signal arrives
        await run(app, "pulse:restart")

    killer = asyncio.ensure_future(restart_soon())
    code, out = await asyncio.wait_for(run(app, "pulse:check", "--interval=0.02"), 10)
    await killer
    assert code == 0


async def test_pulse_work_drains_the_stream_and_stops_on_restart(app, client):
    config = app.make("config")
    config.set("database.redis.connections.default", {"host": "127.0.0.1", "port": 56379, "db": 6})
    config.set("pulse.ingest.driver", "redis")
    config.set("pulse.ingest.redis.stream", "kitsune:pulse-command-test")
    app.make("redis")._clients.clear()
    redis = app.make("redis").connection("default")
    await redis.delete("kitsune:pulse-command-test")
    pulse = app.make("pulse")
    try:
        pulse.record("worked", "k", 1).count()
        await pulse.digest()
        code, out = await run(app, "pulse:work", "--stop-when-empty")
        assert code == 0 and "2 items written" not in out and "1 items written" in out
        assert (await pulse.storage().aggregate("worked", "count", 60))[0]["count"] == 1

        async def restart_soon():
            await asyncio.sleep(0.1)
            await run(app, "pulse:restart")

        killer = asyncio.ensure_future(restart_soon())
        code, out = await asyncio.wait_for(run(app, "pulse:work"), 10)
        await killer
        assert code == 0 and "0 items written" in out
    finally:
        await redis.delete("kitsune:pulse-command-test")
        await app.make("redis").close()


async def test_flush_hands_over_what_commands_and_scheduled_tasks_recorded(app, client):
    from kitsune.facades import Schedule

    pulse = app.make("pulse")
    pulse.record("from-command", "k").count()
    await run(app, "about")
    assert (await pulse.storage().aggregate("from-command", "count", 60))[0]["count"] == 1
    pulse.record("from-schedule", "k").count()
    Schedule.call(lambda: None).every_minute().name("noop")
    await app.make("schedule").run_due()
    assert (await pulse.storage().aggregate("from-schedule", "count", 60))[0]["count"] == 1


async def test_provider_options_and_shutdown(tmp_path):
    from kitsune.foundation import Application
    from kitsune.pulse import PulseServiceProvider

    quiet = Application.configure(tmp_path / "quiet").with_config({"session.driver": "array", "pulse.migrations": False, "pulse.path": "/ops/pulse/"}).create()
    quiet.register(PulseServiceProvider)
    assert quiet.migration_paths == [] and quiet.make("router").url("pulse.index") == "/ops/pulse"
    PulseServiceProvider.ignore_migrations = True
    try:
        other = Application.configure(tmp_path / "other").with_config({"session.driver": "array"}).create()
        other.register(PulseServiceProvider)
        assert other.migration_paths == []
    finally:
        PulseServiceProvider.ignore_migrations = False
    pulse = quiet.make("pulse")
    assert pulse.recorders
    await quiet.ensure_started()
    await quiet.shutdown()
    assert pulse.recorders == []


async def test_edge_cases(app, client):
    from kitsune.events.dispatcher import Dispatcher
    from kitsune.pulse import _BUFFER
    from kitsune.pulse.provider import RecordRequests
    from kitsune.pulse.recorders import source_frame

    assert source_frame(app, []) is None
    assert Entry("t", "k").count().count().aggregates == ["count"]
    config, pulse = app.make("config"), app.make("pulse")
    config.set("pulse.recorders.queues", {"sample_rate": 0.5})
    pulse.register_recorders()
    queues = next(r for r in pulse.recorders if r.name == "queues")
    queues.random = lambda: 0.99
    from kitsune.facades import Queue

    await Queue.push(Pinged())
    assert not any(e.type == "queued" for e in pulse.current().entries)                                   # sampled out

    events = Dispatcher()
    listener = events.listen("thing", lambda: 1)
    events.forget_listener("thing", listener)
    events.forget_listener("thing", listener)                                                             # forgetting twice is harmless
    handler = app.make("exception.handler")
    handler.forget_reporter(lambda exc: None)                                                             # an unknown reporter is ignored

    class Request:
        state = type("S", (), {})()

        def path(self):
            return "/failing"

    async def failing(request):
        raise RuntimeError("downstream")

    with pytest.raises(RuntimeError):
        await RecordRequests(app).handle(Request(), failing)
    assert _BUFFER.get() is None                                                                          # the buffer is closed even when the request blows up


def test_upserts_are_written_for_each_dialect():
    from kitsune.pulse.storage import DatabaseStorage

    sql, extra = DatabaseStorage._upsert("pulse_aggregates", "max", "mysql", {"value": 7})
    assert "ON DUPLICATE KEY UPDATE value = CASE WHEN ? > value THEN ? ELSE value END" in sql and extra == [7, 7]
    sql, extra = DatabaseStorage._upsert("pulse_aggregates", "avg", "mysql", {"value": 7})
    assert sql.endswith("value = (value * count + ?) / (count + 1), count = count + 1") and extra == [7]
    sql, extra = DatabaseStorage._upsert("pulse_aggregates", "count", "mysql", {"value": 1})
    assert sql.endswith("value = value + ?") and extra == [1]
    sql, extra = DatabaseStorage._upsert("pulse_values", "", "mysql", {"timestamp": 5, "value": "v"})
    assert sql.endswith("ON DUPLICATE KEY UPDATE timestamp = ?, value = ?") and extra == [5, "v"]
    sql, extra = DatabaseStorage._upsert("pulse_aggregates", "min", "other", {"value": 7})
    assert "ON CONFLICT (bucket, period, type, aggregate, key_hash) DO UPDATE SET value = CASE WHEN excluded.value < pulse_aggregates.value THEN excluded.value" in sql and extra == []
    sql, _ = DatabaseStorage._upsert("pulse_values", "", "other", {})
    assert sql.endswith("ON CONFLICT (type, key_hash) DO UPDATE SET timestamp = excluded.timestamp, value = excluded.value")
    assert DatabaseStorage._dialect(type("C", (), {"grammar": type("MySQLGrammar", (), {})()})()) == "mysql"
