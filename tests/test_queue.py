"""Jobs, drivers, the worker's retry/failure rules, chains, unique jobs, middleware, batches and the fake."""
import asyncio
import datetime as dt
import json
import decimal
import secrets
import uuid

import pytest

from kitsune.facades import Bus, Queue
from kitsune.queue import (
    Batch, FailJob, Job, JobSerialisationError, RateLimited, Skip, ThrottlesExceptions, Worker, WithoutOverlapping,
)
from kitsune.queue.drivers import DatabaseDriver, MemoryDriver, RedisDriver, _delay_seconds
from kitsune.queue.events import JobFailed, JobProcessed, JobProcessing
from kitsune.queue.job import deserialise_job, serialise_job
from kitsune.queue.manager import SyncDriver
from app.models.user import User

LOG: list = []


@pytest.fixture(autouse=True)
def clear_log():
    LOG.clear()


class Note(Job):
    def __init__(self, text="x"):
        self.text = text

    async def handle(self):
        LOG.append(("note", self.text, self.attempts))


class Flaky(Job):
    tries = 3
    backoff = [0, 0]

    def __init__(self, fail_times=2):
        self.fail_times = fail_times

    async def handle(self):
        LOG.append(("flaky", self.attempts))
        if self.attempts <= self.fail_times:
            raise RuntimeError(f"boom {self.attempts}")

    async def failed(self, exception):
        LOG.append(("failed-hook", str(exception)))


class Hopeless(Job):
    tries = 2

    async def handle(self):
        raise ValueError("never works")

    async def failed(self, exception):
        raise RuntimeError("a broken failed() hook must not hide the failure")


class Slow(Job):
    timeout = 0.05

    async def handle(self):
        await asyncio.sleep(1)


class Abort(Job):
    tries = 5

    async def handle(self):
        self.fail(RuntimeError("fatal, do not retry"))


class Later(Job):
    tries = 3

    async def handle(self):
        LOG.append(("later", self.attempts))
        if self.attempts == 1:
            self.release(0)


class Step(Job):
    def __init__(self, name, boom=False):
        self.name, self.boom = name, boom

    async def handle(self):
        LOG.append(("step", self.name))
        if self.boom:
            raise RuntimeError(self.name)


class WithUser(Job):
    delete_when_missing_models = False

    def __init__(self, user, when=None, amount=None, uid=None, tags=None):
        self.user, self.when, self.amount, self.uid, self.tags = user, when, amount, uid, tags

    async def handle(self):
        LOG.append(("user", self.user.id, self.when, self.amount, self.uid, self.tags))


class Disposable(WithUser):
    delete_when_missing_models = True


class Single(Job):
    unique_for = 60

    def __init__(self, key="k"):
        self.key = key

    def unique_id(self):
        return self.key

    async def handle(self):
        LOG.append(("single", self.key))


class Guarded(Job):
    tries = 5

    def __init__(self, tag):
        self.tag = tag

    def middleware(self):
        return [WithoutOverlapping("shared", release_after=1)]

    async def handle(self):
        LOG.append(("guarded-start", self.tag))
        await asyncio.sleep(0.1)
        LOG.append(("guarded-end", self.tag))


class Skippy(Job):
    def middleware(self):
        return [Skip.when(True)]

    async def handle(self):
        LOG.append(("skippy ran",))


class Throttled(Job):
    tries = 9

    def middleware(self):
        return [ThrottlesExceptions(2, 60, 0, key="t")]

    async def handle(self):
        LOG.append(("throttled", self.attempts))
        raise RuntimeError("down")


class Limited(Job):
    tries = 9

    def middleware(self):
        return [RateLimited("jobs")]

    async def handle(self):
        LOG.append(("limited",))


async def then_cb(batch):
    LOG.append(("then", batch.name))


async def catch_cb(batch):
    LOG.append(("catch",))


async def finally_cb(batch):
    LOG.append(("finally", await batch.processed_jobs(), await batch.failed_jobs()))


class BatchItem(Job):
    def __init__(self, n, boom=False):
        self.n, self.boom = n, boom

    async def handle(self):
        batch = await Batch.find(self.batch_id)
        if await batch.cancelled():
            return
        LOG.append(("item", self.n))
        if self.boom:
            raise RuntimeError("bad item")


BACKENDS = ["memory", "database", "redis", "sqs", "beanstalkd"]


@pytest.fixture(params=BACKENDS)
async def backend(request, app, client, aws):
    cfg = app.make("config")
    if request.param == "sqs":
        from kitsune.support.aws import AwsClient

        suffix = f"-{secrets.token_hex(3)}"
        sqs = AwsClient(aws, "sqs")
        for name in ("default", "other", "high", "low", "q", "special"):
            await sqs.request("POST", aws["endpoint"] + "/", headers={"Content-Type": "application/x-amz-json-1.0", "X-Amz-Target": "AmazonSQS.CreateQueue"},
                              body=json.dumps({"QueueName": name + suffix}).encode())
        cfg.set("queue.connections.sqs", {"driver": "sqs", "queue": "default", "suffix": suffix, **aws})
    if request.param == "beanstalkd":
        cfg.set("queue.connections.beanstalkd", {"driver": "beanstalkd", "host": "127.0.0.1", "port": 51300, "queue": "default"})
    cfg.set("cache.stores.redis.port", 56379)
    cfg.set("cache.stores.redis.prefix", f"q{secrets.token_hex(3)}:")
    cfg.set("queue.connections.redis.port", 56379)
    cfg.set("queue.connections.redis.prefix", f"qq{secrets.token_hex(3)}:")
    cfg.set("queue.default", request.param)
    yield request.param
    await app.make("queue").clear()
    await app.make("cache").close()


async def work(app, **kw):
    kw.setdefault("stop_when_empty", True)
    kw.setdefault("sleep", 0.01)
    return await Worker(app).run(**kw)


# ---- the basics, on every real driver ---------------------------------------------------------------------------------------------
async def test_dispatch_and_process(app, backend):
    await Note.dispatch("hello")
    await Note.dispatch("again").on_queue("other")
    assert await app.make("queue").size() == 1 and await app.make("queue").size("other") == 1
    assert await work(app) == 1 and LOG == [("note", "hello", 1)]
    assert await work(app, queues=["other"]) == 1 and LOG[-1] == ("note", "again", 1)
    assert await app.make("queue").size() == 0


async def test_queues_are_worked_in_priority_order(app, backend):
    await Note.dispatch("low").on_queue("low")
    await Note.dispatch("high").on_queue("high")
    await work(app, queues=["high", "low"])
    assert [e[1] for e in LOG] == ["high", "low"]


async def test_delayed_jobs_wait_for_their_time(app, backend):
    await Note.dispatch("later").delay(1)
    await Note.dispatch("timedelta").delay(dt.timedelta(seconds=1))
    assert await work(app) == 0 and LOG == []
    await asyncio.sleep(1.3)
    assert await work(app) == 2


async def test_retries_with_backoff_then_success(app, backend):
    await Flaky.dispatch(2)
    await work(app, max_jobs=5, max_time=3)
    assert [e for e in LOG if e[0] == "flaky"] == [("flaky", 1), ("flaky", 2), ("flaky", 3)]
    assert await app.make("queue").failed.count() == 0


async def test_exhausted_retries_are_recorded_and_the_failed_hook_runs(app, backend):
    await Flaky.dispatch(99)
    await work(app, max_jobs=5, max_time=3)
    failed = await app.make("queue").failed.all()
    assert len(failed) == 1 and "boom 3" in failed[0]["exception"] and ("failed-hook", "boom 3") in LOG
    assert await app.make("queue").size() == 0


async def test_a_broken_failed_hook_does_not_hide_the_failure(app, backend):
    await Hopeless.dispatch()
    await work(app, max_jobs=5, max_time=3)
    assert len(await app.make("queue").failed.all()) == 1


async def test_timeout_fail_and_release_semantics(app, backend):
    await Slow.dispatch()
    await Abort.dispatch()
    await Later.dispatch()
    await work(app, max_jobs=10, max_time=3)
    assert LOG.count(("later", 1)) == 1 and ("later", 2) in LOG                       # released, then ran again
    failed = {__import__("json").loads(r["payload"])["job"].split(":")[1]: r for r in await app.make("queue").failed.all()}
    assert set(failed) == {"Slow", "Abort"} and "fatal" in failed["Abort"]["exception"]


async def test_release_beyond_max_tries_fails_the_job(app, backend):
    class_path = "test_queue:Later"
    payload_job = Later()
    payload_job.tries = 1
    await app.make("queue").push(payload_job)
    await work(app, max_jobs=3, max_time=2)
    assert [r["queue"] for r in await app.make("queue").failed.all()] == ["default"]


async def test_chains_run_in_order_and_stop_at_the_first_failure(app, backend):
    await Step.dispatch("a").chain([Step("b"), Step("c")])
    await work(app, max_jobs=10, max_time=3)
    assert [e[1] for e in LOG] == ["a", "b", "c"]
    LOG.clear()
    await Bus.chain([Step("x"), Step("y", boom=True), Step("z")]).on_queue("default")
    await work(app, max_jobs=10, max_time=3)
    assert [e[1] for e in LOG] == ["x", "y"] and len(await app.make("queue").failed.all()) == 1      # z never ran


async def test_models_dates_and_rich_values_survive_the_round_trip(app, backend):
    user = await User.create({"name": "Q", "email": "q@example.com", "password": "x"})
    when = dt.datetime(2024, 5, 6, 7, 8, 9)
    uid = uuid.uuid4()
    await WithUser.dispatch(user, when=when, amount=decimal.Decimal("9.99"), uid=uid, tags=["a", {"b": dt.date(2024, 1, 2)}])
    await work(app)
    assert LOG == [("user", user.id, when, decimal.Decimal("9.99"), uid, ["a", {"b": dt.date(2024, 1, 2)}])]


async def test_a_deleted_model_fails_the_job_or_silently_drops_it(app, backend):
    keep = await User.create({"name": "K", "email": "k@example.com", "password": "x"})
    drop = await User.create({"name": "D", "email": "d@example.com", "password": "x"})
    await WithUser.dispatch(keep)
    await Disposable.dispatch(drop)
    await keep.delete()
    await drop.delete()
    await work(app, max_jobs=5, max_time=2)
    assert LOG == [] and len(await app.make("queue").failed.all()) == 1                # WithUser failed; Disposable was deleted quietly


async def test_unique_jobs_are_only_queued_once_until_they_finish(app, backend):
    assert await Single.dispatch("a") is not None
    assert await Single.dispatch("a") is None and await Single.dispatch("b") is not None
    assert await app.make("queue").size() == 2
    await work(app)
    assert sorted(e[1] for e in LOG) == ["a", "b"]
    assert await Single.dispatch("a") is not None                                      # the lock was released when it finished


async def test_two_workers_never_process_the_same_job(app, backend):
    for i in range(30):
        await Note.dispatch(str(i))
    await asyncio.gather(*[work(app, max_time=5) for _ in range(3)])
    assert sorted(e[1] for e in LOG) == sorted(str(i) for i in range(30))              # every job exactly once


async def test_without_overlapping_serialises_jobs_sharing_a_key(app, backend):
    await Guarded.dispatch("one")
    await Guarded.dispatch("two")
    await asyncio.gather(*[work(app, stop_when_empty=False, sleep=0.05, max_time=2.5) for _ in range(2)])   # keep polling: a released job is delayed
    starts = [i for i, e in enumerate(LOG) if e[0] == "guarded-start"]
    ends = [i for i, e in enumerate(LOG) if e[0] == "guarded-end"]
    assert len(starts) == 2 and starts[1] > ends[0]                                    # the second only started after the first ended


async def test_skip_throttled_exceptions_and_rate_limited_middleware(app, backend):
    from kitsune.http.middleware import Limit

    await Skippy.dispatch()
    await Throttled.dispatch()
    app.make("rate.limiter").for_("jobs", lambda job: Limit.per_minute(1).by("all"))
    await Limited.dispatch()
    await Limited.dispatch()
    await work(app, max_jobs=12, max_time=3)
    assert ("skippy ran",) not in LOG
    assert len([e for e in LOG if e[0] == "throttled"]) == 2                           # after 2 exceptions it stops running the job
    assert LOG.count(("limited",)) == 1                                                 # the second was released: the limit is 1/minute


async def test_events_are_dispatched_for_the_job_lifecycle(app, backend):
    seen = []
    app.make("events").listen(JobProcessing, lambda e: seen.append("processing"))
    app.make("events").listen(JobProcessed, lambda e: seen.append("processed"))
    app.make("events").listen(JobFailed, lambda e: seen.append("failed"))
    await Note.dispatch()
    await Abort.dispatch()
    await work(app)
    assert seen.count("processing") == 2 and "processed" in seen and "failed" in seen


async def test_batches_run_callbacks_track_progress_and_can_be_cancelled(app, backend):
    batch = await Bus.batch([BatchItem(1), BatchItem(2), BatchItem(3)]).name("imports").then(then_cb).finally_(finally_cb).dispatch()
    assert batch.total_jobs == 3 and await batch.pending_jobs() == 3 and await batch.progress() == 0
    await work(app)
    assert sorted(e[1] for e in LOG if e[0] == "item") == [1, 2, 3] and ("then", "imports") in LOG and ("finally", 3, 0) in LOG
    again = await Batch.find(batch.id)
    assert await again.progress() == 100 and await again.finished() and await again.pending_jobs() == 0 and not await again.cancelled()
    assert await Bus.find_batch("nope") is None

    LOG.clear()
    failing = await Bus.batch([BatchItem(1), BatchItem(2, boom=True), BatchItem(3)]).catch(catch_cb).finally_(finally_cb).dispatch()
    await work(app, max_jobs=10, max_time=3)
    assert ("catch",) in LOG and await failing.cancelled() and await failing.failed_jobs() == 1

    LOG.clear()
    tolerant = await Bus.batch([BatchItem(1, boom=True), BatchItem(2)]).allow_failures().then(then_cb).dispatch()
    await work(app, max_jobs=10, max_time=3)
    assert ("then", "") in LOG and not await tolerant.cancelled()


async def test_batch_callbacks_must_be_importable():
    with pytest.raises(TypeError, match="importable"):
        Bus.batch([]).then(lambda b: None)
    batch = Bus.batch([]).name("n").on_queue("q").on_connection("memory").then("test_queue:then_cb")
    assert batch.meta["then"] == ["test_queue:then_cb"]


# ---- failed jobs, sync driver, dispatch helpers, serialisation safety, fake -----------------------------------------------------------
async def test_failed_job_provider_and_retry_via_the_console(app, backend):
    await Abort.dispatch()
    await work(app)
    provider = app.make("queue").failed
    row = (await provider.all())[0]
    assert (await provider.find(row["uuid"]))["uuid"] == row["uuid"] and await provider.find("nope") is None
    kernel = app.make("console")
    out = await _run(kernel, ["queue:failed"])
    assert row["uuid"] in out
    assert "pushed back" in await _run(kernel, ["queue:retry", row["uuid"]])
    assert await provider.count() == 0 and await app.make("queue").size() == 1
    await work(app)
    assert len(await provider.all()) == 1                                              # it fails again, as it should
    assert "deleted successfully" in await _run(kernel, ["queue:forget", (await provider.all())[0]["uuid"]])
    assert await _run(kernel, ["queue:forget", "nope"]) and await provider.count() == 0
    await Abort.dispatch()
    await work(app)
    assert "pushed" in await _run(kernel, ["queue:retry", "all"])
    assert "No matching" in await _run(kernel, ["queue:retry", "ghost"])
    await work(app)
    await _run(kernel, ["queue:flush"])
    assert await provider.count() == 0 and "No failed jobs" in await _run(kernel, ["queue:failed"])


async def _run(kernel, argv):
    import io

    from kitsune.console.command import Output

    out = Output(io.StringIO(), colour=False)
    await kernel.run(argv, out)
    return out.stream.getvalue()


async def test_queue_work_clear_size_and_restart_commands(app, backend):
    kernel = app.make("console")
    for i in range(3):
        await Note.dispatch(str(i))
    assert (await _run(kernel, ["queue:size"])).strip() == "3"
    assert "Cleared 3" in await _run(kernel, ["queue:clear"])
    await Note.dispatch("w1")
    await Note.dispatch("w2")
    assert "Processed 1" in await _run(kernel, ["queue:work", "--once", "--sleep=0"])
    assert "Processed 1" in await _run(kernel, ["queue:listen", "--stop-when-empty", "--sleep=0"])
    await _run(kernel, ["queue:restart"])
    assert await Worker(app).should_restart() is False                                  # a *new* worker started after the signal is fine
    old = Worker(app)
    old.started_at = 0
    assert await old.should_restart() is True
    assert await work(app, tries=1) == 0


async def test_sync_driver_runs_inline_and_propagates_errors(app, client):
    app.make("config").set("queue.default", "sync")
    await Note.dispatch("inline")
    assert LOG == [("note", "inline", 1)]
    with pytest.raises(ValueError, match="never works"):
        await Hopeless.dispatch()
    await Step.dispatch("1").chain([Step("2")])
    assert [e[1] for e in LOG[-2:]] == ["1", "2"]
    assert await Single.dispatch("s") is not None and await Single.dispatch("s") is not None   # lock released after the inline run
    assert isinstance(app.make("queue").connection(), SyncDriver)


async def test_dispatch_helpers_and_dispatch_sync(app, client):
    app.make("config").set("queue.default", "memory")
    assert await Note.dispatch_if(False, "no") is None and await Note.dispatch_unless(True, "no") is None
    assert await Note.dispatch_if(True, "yes") is not None and await Note.dispatch_unless(False, "yes2") is not None
    assert await app.make("queue").size() == 2
    await Note.dispatch_sync("now")
    assert LOG[-1][:2] == ("note", "now")
    pipeline = Note.with_chain([Step("after")]).dispatch(Note("first"))
    await pipeline
    assert await app.make("queue").size() == 3


async def test_a_job_can_name_its_own_connection_and_queue(app, client):
    class Routed(Job):
        connection = "memory"
        queue = "special"

    import sys

    sys.modules[__name__].Routed = Routed        # importable for the payload; local classes themselves are refused (tested below)
    Routed.__qualname__ = "Routed"
    app.make("config").set("queue.default", "sync")
    await Routed.dispatch()
    assert await app.make("queue").size("special", "memory") == 1


async def test_unqueueable_jobs_are_rejected_with_clear_errors(app, client):
    class Local(Job):
        async def handle(self):
            pass

    with pytest.raises(JobSerialisationError, match="inside a function"):
        serialise_job(Local())

    class Odd(Job):
        def __init__(self):
            self.handle_obj = object()

    Odd.__module__, Odd.__qualname__ = __name__, "Odd"
    with pytest.raises(JobSerialisationError, match="Cannot serialise"):
        serialise_job(Odd())

    class BadKeys(Job):
        def __init__(self):
            self.d = {1: 2}

    BadKeys.__module__, BadKeys.__qualname__ = __name__, "BadKeys"
    with pytest.raises(JobSerialisationError, match="string keys"):
        serialise_job(BadKeys())


async def test_tampered_payloads_cannot_load_arbitrary_classes(app, client):
    for evil in ("os:system", "builtins:object", "test_queue:LOG", "kitsune.queue.drivers:MemoryDriver"):
        with pytest.raises(Exception):
            await deserialise_job({"job": evil, "data": {}})
    with pytest.raises(JobSerialisationError, match="non-model"):
        await deserialise_job({"job": "test_queue:Note", "data": {"x": {"__model__": "os:system", "key": 1}}})
    ok = await deserialise_job({"job": "test_queue:Note", "data": {"text": "fine"}})
    assert ok.text == "fine"


async def test_queue_fake_records_and_asserts(app, client):
    fake = Queue.fake()
    await Note.dispatch("a").on_queue("high")
    await Note.dispatch("b")
    await Step.dispatch("1").chain([Step("2")])
    fake.assert_pushed(Note, times=2)
    fake.assert_pushed(Note, lambda j: j.text == "a")
    fake.assert_pushed_on("high", Note)
    fake.assert_not_pushed(Hopeless)
    fake.assert_chained(Step, [Step])
    with pytest.raises(AssertionError):
        fake.assert_pushed(Hopeless)
    with pytest.raises(AssertionError):
        fake.assert_pushed(Note, times=5)
    with pytest.raises(AssertionError):
        fake.assert_pushed_on("low", Note)
    with pytest.raises(AssertionError):
        fake.assert_not_pushed(Note)
    with pytest.raises(AssertionError):
        fake.assert_chained(Note, [Step])
    with pytest.raises(AssertionError):
        fake.assert_nothing_pushed()
    await fake.run_now(Note("direct"))
    assert Bus.fake() is app.make("queue")


def test_driver_and_manager_configuration_errors(app):
    manager = app.make("queue")
    with pytest.raises(KeyError):
        manager.connection("nope")
    app.make("config").set("queue.connections.bad", {"driver": "pigeon"})
    with pytest.raises(ValueError, match="Unsupported queue driver"):
        manager.connection("bad")
    assert _delay_seconds(None) == 0 and _delay_seconds(5) == 5 and _delay_seconds(dt.timedelta(seconds=7)) == 7
    assert _delay_seconds(dt.datetime.now() + dt.timedelta(seconds=30)) in (29, 30) and _delay_seconds(-3) == 0


async def test_memory_driver_reclaims_jobs_reserved_by_a_dead_worker():
    driver = MemoryDriver(retry_after=0)
    await driver.push("q", {"id": "1", "attempts": 0})
    first = await driver.pop("q")
    again = await driver.pop("q")                                        # retry_after=0: the reservation is already stale
    assert first.attempts == 1 and again.attempts == 2
    await driver.delete("q", again)
    assert await driver.size("q") == 0 and await driver.clear("q") == 0
