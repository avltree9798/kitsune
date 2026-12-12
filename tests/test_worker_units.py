"""Worker edge cases: model deletion, release limits, max time, restart signals and chained/batched failure paths."""
import pytest
from pyloquent.exceptions import ModelNotFoundException

from kitsune.facades import Queue
from kitsune.queue import Job, Worker
from kitsune.queue.job import ReleaseJob
from app.models.user import User

LOG: list = []


@pytest.fixture(autouse=True)
def reset(app):
    LOG.clear()
    app.make("config").set("queue.default", "memory")


class Vanishing(Job):
    delete_when_missing_models = True

    async def handle(self):
        raise ModelNotFoundException(User, 1)


class Persistent(Vanishing):
    delete_when_missing_models = False
    tries = 1


class Releasing(Job):
    tries = 2

    async def handle(self):
        await self.release(0)


class Step(Job):
    tries = 1

    def __init__(self, boom=False):
        self.boom = boom

    async def handle(self):
        LOG.append("step")
        if self.boom:
            raise RuntimeError("boom")


class WithUser(Job):
    delete_when_missing_models = True

    def __init__(self, user):
        self.user = user

    async def handle(self):
        LOG.append("ran")


class WithUserKept(WithUser):
    delete_when_missing_models = False


async def drain(app, **kw):
    return await Worker(app).run(stop_when_empty=True, sleep=0.01, **kw)


async def test_handle_time_model_deletion_follows_the_jobs_flag(app, client):
    manager = app.make("queue")
    await Queue.push(Vanishing())
    await Queue.push(Persistent())
    assert await drain(app) == 2 and await manager.size() == 0
    assert await app.make("queue").failed.count() == 1


async def test_jobs_whose_models_vanished_before_they_could_be_loaded(app, client):
    gone, kept = await User.create({"name": "G", "email": "g@example.com", "password": "x"}), await User.create({"name": "K", "email": "k@example.com", "password": "x"})
    await Queue.push(WithUser(gone))
    await Queue.push(WithUserKept(kept))
    await gone.delete()
    await kept.delete()
    assert await drain(app) == 2 and LOG == []
    assert len(await app.make("queue").failed.all()) == 1                                         # only the job that didn't opt in to silent deletion


async def test_release_is_bounded_by_tries_and_max_time_stops_the_loop(app, client):
    await Queue.push(Releasing())
    assert await drain(app, tries=1) == 1 and len(await app.make("queue").failed.all()) == 1
    await Queue.push(Releasing())
    await Queue.push(Step())
    assert await drain(app, max_jobs=1) == 1
    worker = Worker(app)
    assert await worker.run(stop_when_empty=False, sleep=0.01, max_time=0.05) >= 0                  # an empty queue is left when the time is up


async def test_restart_signal_stops_a_running_worker(app, client):
    worker = Worker(app)
    worker.started_at = 0
    await app.make("cache").store().put("queue:restart", 9999999999, 60)
    await Queue.push(Step())
    assert await worker.run(sleep=0.01) == 1                                                       # processes the job, then sees the restart signal


async def test_failed_batches_and_chains_continue_or_stop(app, client):
    from kitsune.facades import Bus

    batch = await Bus.batch([Step(), Step(boom=True)]).dispatch()
    await drain(app)
    refreshed = await type(batch).find(batch.id)
    assert await refreshed.failed_jobs() == 1 and await refreshed.processed_jobs() == 2
    await Bus.chain([Step(), Step()]).dispatch()
    assert await drain(app) == 2
    LOG.clear()
    await Bus.chain([Step(boom=True), Step()]).dispatch()
    assert await drain(app) == 1 and LOG == ["step"]
