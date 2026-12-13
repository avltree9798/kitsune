"""Taps: the observation points behind Telescope, Horizon and Pulse. Each subsystem announces what it does, and costs nothing when nobody listens."""
import asyncio
import io

import pytest

from kitsune.cache import Repository
from kitsune.cache.stores import MemoryStore
from kitsune.client import HttpClient
from kitsune.console.command import Output
from kitsune.console.kernel import ConsoleKernel
from kitsune.database.manager import DatabaseManager
from kitsune.database.model import Model, _ModelTaps
from kitsune.events.dispatcher import Dispatcher
from kitsune.log.manager import Channel
from kitsune.queue.batch import Batch
from kitsune.scheduling.schedule import ScheduledEvent
from kitsune.support.redis import RedisManager
from kitsune.support.taps import Taps
from kitsune.view.factory import ViewFactory

ALL = (Model, Channel, ViewFactory, DatabaseManager, HttpClient, ScheduledEvent, ConsoleKernel, RedisManager, Batch, Repository)


@pytest.fixture
def silent():
    """Nobody is listening: take every registered callback away (and put them back afterwards)."""
    saved = [(owner, list(owner.taps._callbacks)) for owner in ALL]
    for owner, _ in saved:
        owner.taps.clear()
    yield
    for owner, callbacks in saved:
        owner.taps._callbacks[:] = callbacks


async def test_taps_swallow_failures_and_schedule_coroutines():
    taps, seen = Taps(), []

    async def slow(value):
        seen.append(("async", value))

    def fast(value):
        seen.append(("sync", value))

    def broken(value):
        raise RuntimeError("a tap must never break what it observes")

    assert not taps
    for callback in (broken, fast, slow):
        taps.add(callback)
    assert taps
    await taps.emit(1)
    assert seen == [("sync", 1), ("async", 1)]
    taps.emit_sync(2)
    await asyncio.sleep(0)
    assert ("sync", 2) in seen and ("async", 2) in seen
    taps.remove(fast)
    taps.remove(fast)                                                                                 # removing twice is harmless
    taps.clear()
    assert not taps


def test_coroutine_callbacks_are_dropped_when_there_is_no_loop():
    taps, seen = Taps(), []

    async def slow(value):
        seen.append(value)

    taps.add(slow)
    taps.emit_sync(1)                                                                                 # no running loop: the coroutine is closed, not leaked
    assert seen == []


async def test_nothing_is_announced_when_nobody_listens(app, client, silent):
    from app.models.post import Post

    out = Output(io.StringIO(), colour=False)
    assert await app.make("console").run(["about"], out) == 0
    cache = Repository(MemoryStore(), "")
    await cache.put("a", 1)
    await cache.forever("b", 2)
    assert await cache.get("a") == 1 and await cache.get("missing") is None
    await cache.forget("a")
    app.make("log").info("quiet")
    assert app.make("view").make("welcome", {"title": "x"}).render()
    from kitsune.facades import Bus

    assert (await Bus.batch([]).dispatch()).id
    post = await Post.create({"title": "nobody is watching"})
    await post.delete()
    await Dispatcher().dispatch("noise")


async def test_the_model_observer_announces_every_lifecycle_stage():
    seen = []
    listener = Model.taps.add(lambda action, model: seen.append((action, model)))
    try:
        observer = _ModelTaps()
        for stage in ("created", "updated", "deleted", "restored"):
            await getattr(observer, stage)("a model")
        assert seen == [(stage, "a model") for stage in ("created", "updated", "deleted", "restored")]
    finally:
        Model.taps.remove(listener)
