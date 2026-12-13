"""Octane: shared tables across processes, concurrent tasks, hooks, and the real server with workers, reload and stop."""
import asyncio
import io
import json
import multiprocessing
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

from kitsune.console.command import Output
from kitsune.console.installer import create_project
from kitsune.octane import Octane, OctaneError, Table, read_state


def _bump(path, count):
    table = Table(__import__("pathlib").Path(path), 50, {"hits": "int", "name": "string:20"})
    for _ in range(count):
        table.increment("shared", "hits")


def test_a_table_stores_rows_and_keeps_them_in_declared_shape(tmp_path):
    table = Table(tmp_path / "t.table", 5, {"name": "string:5", "votes": "int", "score": "float"})
    table.set("a", {"name": "abcdefghij", "votes": "3", "score": 1.5})
    assert table.get("a") == {"name": "abcde", "votes": 3, "score": 1.5} and table.get("a", "votes") == 3 and table.get("missing") is None and table.exists("a") and not table.exists("b")
    table.set("a", {"votes": 9})
    assert table.get("a") == {"name": "", "votes": 9, "score": 0.0}
    assert table.increment("a", "votes", 2) == 11 and table.decrement("a", "votes") == 10 and table.increment("fresh", "votes") == 1 and table.count() == 2
    assert table.all() == {"a": {"name": "", "votes": 10, "score": 0.0}, "fresh": {"name": "", "votes": 1, "score": 0.0}}
    for key in ("b", "c", "d"):
        table.set(key, {})
    with pytest.raises(OctaneError, match="full"):
        table.set("e", {})
    assert table.delete("b") and not table.delete("b") and table.count() == 4
    table.set("e", {"votes": 5})
    assert all(table.exists(k) for k in ("a", "fresh", "c", "d", "e"))                                    # deleting does not lose rows that probed past the gap
    with pytest.raises(OctaneError, match="no column"):
        table.set("x", {"nope": 1})
    for bad in ("", "k" * 300):
        with pytest.raises(OctaneError, match="1 to 255"):
            table.set(bad, {})
    table.clear()
    assert table.count() == 0 and table.all() == {}
    sparse = Table(tmp_path / "sparse.table", 64, {"n": "int"})
    for number in range(20):
        sparse.set(f"key{number}", {"n": number})
    for number in range(0, 20, 2):
        assert sparse.delete(f"key{number}")
    assert sparse.count() == 10 and all(sparse.get(f"key{n}", "n") == n for n in range(1, 20, 2))
    with pytest.raises(OctaneError, match="does not fit"):
        Table(tmp_path / "small.table", 2, {"name": "string:500"}, row_bytes=10).set("k", {"name": "x" * 500})
    table.close()


def test_workers_share_a_table(tmp_path):
    path = str(tmp_path / "shared.table")
    Table(tmp_path / "shared.table", 50, {"hits": "int", "name": "string:20"}).set("shared", {"hits": 0})
    processes = [multiprocessing.get_context("spawn").Process(target=_bump, args=(path, 40)) for _ in range(4)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(60)
    assert Table(tmp_path / "shared.table", 50, {"hits": "int", "name": "string:20"}).get("shared", "hits") == 160                # no update was lost


async def test_tables_declared_in_config_concurrency_and_hooks(app, client):
    octane = app.make("octane")
    app.make("config").set("octane.tables", {"visits": {"rows": 10, "columns": {"count": "int"}}})
    app.make("config").set("app.name", "t")
    table = octane.table("visits")
    assert octane.table("visits") is table
    table.set("home", {"count": 1})
    assert table.get("home", "count") == 1
    with pytest.raises(OctaneError, match="not declared"):
        octane.table("nothing")
    async def slow():
        await asyncio.sleep(0.05)
        return "slow"

    def blocking():
        time.sleep(0.05)
        return "blocking"

    async def returns_coroutine_from_thread():
        return "plain"

    started = time.perf_counter()
    assert await octane.concurrently([slow, blocking, slow]) == ["slow", "blocking", "slow"]
    assert time.perf_counter() - started < 0.12
    assert await octane.concurrently({"a": slow, "b": blocking}) == {"a": "slow", "b": "blocking"}
    assert await octane.concurrently([lambda: returns_coroutine_from_thread()]) == ["plain"]
    with pytest.raises(OctaneError, match="did not finish"):
        await octane.concurrently([lambda: time.sleep(0.5)], timeout_ms=50)
    seen = []
    octane.listen("request_terminated", lambda application: seen.append("done"))

    async def asynchronous(application):
        seen.append("async")

    octane.listen("request_terminated", asynchronous)
    from kitsune.facades import Route
    from kitsune.support.context import Context

    Route.get("/octane-ping", lambda: "pong").middleware("web")
    assert (await client.get("/octane-ping")).text == "pong"
    assert seen == ["done", "async"]
    from kitsune.octane import FlushAfterRequest

    async def handler(request):
        Context.add("leak", 1)
        return "ok"

    assert await FlushAfterRequest(app).handle(None, handler) == "ok" and Context.get("leak") is None   # per-request state does not survive the request
    seen.clear()
    with pytest.raises(RuntimeError):
        async def failing(request):
            raise RuntimeError("boom")

        await FlushAfterRequest(app).handle(None, failing)
    assert seen == ["done", "async"]                                                                       # even a failed request is cleaned up after
    with pytest.raises(OctaneError, match="Unknown Octane event"):
        octane.listen("nothing", lambda a: None)
    await octane.fire("worker_starting")


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _shokunin(project, *args, **kwargs):
    env = {**os.environ}
    env.pop("APP_ENV", None)
    return subprocess.run([sys.executable, "shokunin", *args], cwd=project, capture_output=True, text=True, env=env, timeout=60, **kwargs)


def test_the_server_runs_workers_reloads_and_stops(tmp_path):
    project = create_project("octane-app", tmp_path)
    (project / "routes" / "web.py").write_text((project / "routes" / "web.py").read_text() + "\nimport os\nRoute.get('/pid', lambda: {'pid': os.getpid()})\n")
    _shokunin(project, "migrate")
    assert _shokunin(project, "octane:status").returncode == 1 and "not running" in _shokunin(project, "octane:status").stdout
    assert _shokunin(project, "octane:reload").returncode == 1 and _shokunin(project, "octane:stop").returncode == 1
    port = _free_port()
    env = {**os.environ}
    env.pop("APP_ENV", None)
    server = subprocess.Popen([sys.executable, "shokunin", "octane:start", "--port", str(port), "--workers=2", "--max-requests=0"], cwd=project, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)

    def pids():
        found = set()
        for _ in range(40):
            try:
                found.add(json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/pid", timeout=2).read())["pid"])
            except OSError:
                time.sleep(0.2)
        return found

    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/up", timeout=1)
                break
            except OSError:
                if server.poll() is not None:
                    pytest.fail("server exited early:\n" + (server.stdout.read() if server.stdout else ""))
                time.sleep(0.2)
        else:
            pytest.fail("the server did not start")
        before = pids()
        assert 1 <= len(before) <= 2 and os.getpid() not in before
        status = _shokunin(project, "octane:status")
        assert status.returncode == 0 and f":{port}" in status.stdout and "2 worker(s)" in status.stdout
        assert _shokunin(project, "octane:start", "--port", str(_free_port())).returncode == 1                  # already running
        assert _shokunin(project, "octane:reload").returncode == 0
        time.sleep(2.5)
        after = pids()
        assert after and not (after & before), (before, after)                                                  # the workers are new processes
        assert _shokunin(project, "octane:stop").returncode == 0
        assert server.wait(timeout=20) is not None
        assert read_state(type("A", (), {"base_path": lambda self, *p: str(project.joinpath(*p))})()) is None
    finally:
        if server.poll() is None:
            server.kill()


def test_watching_for_changes(tmp_path):
    project = create_project("watched", tmp_path)
    port = _free_port()
    env = {**os.environ}
    env.pop("APP_ENV", None)
    server = subprocess.Popen([sys.executable, "shokunin", "octane:start", "--port", str(port), "--workers=1", "--watch"], cwd=project, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/up", timeout=1)
                break
            except OSError:
                if server.poll() is not None:
                    pytest.fail("server exited early:\n" + (server.stdout.read() if server.stdout else ""))
                time.sleep(0.2)
        else:
            pytest.fail("the server did not start")
        assert _shokunin(project, "octane:stop").returncode == 0
        assert server.wait(timeout=20) is not None
    finally:
        if server.poll() is None:
            server.kill()


def test_start_options(tmp_path, monkeypatch):
    from kitsune.foundation import Application
    from kitsune.octane import OctaneServiceProvider

    root = tmp_path / "p"
    root.mkdir()
    app = Application.configure(root).with_config({"session.driver": "array", "octane.tables": {"t": {"rows": 4, "columns": {"n": "int"}}}}).create()
    app.register(OctaneServiceProvider)
    assert app.make("octane").table("t").count() == 0
    console = app.make("console")
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda command: calls.append(command) or 0)
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/granian" if name == "granian" else None)
    assert console.main(["octane:start", "--server=granian", "--workers=3", "--port=9001", "--watch"]) == 0
    assert calls[0][:1] == ["/usr/bin/granian"] and "--workers" in calls[0] and "3" in calls[0] and "--reload" in calls[0] and calls[0][-1] == "bootstrap.app:app"
    assert read_state(app) is None                                                                          # the state file is removed when the server ends
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert console.main(["octane:start", "--server=granian"]) == 1
    assert console.main(["octane:start", "--server=gunicorn"]) == 1
    calls.clear()
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/granian")
    assert console.main(["octane:start", "--server=granian", "--max-requests=0"]) == 0 and "--workers-lifetime" not in calls[0] and "--reload" not in calls[0]


def test_stale_state_is_cleaned_up(tmp_path):
    root = tmp_path / "p"
    (root / "storage" / "logs").mkdir(parents=True)
    state = root / "storage" / "logs" / "octane-server-state.json"
    state.write_text(json.dumps({"pid": 999999999, "host": "127.0.0.1", "port": 1, "workers": 1, "server": "uvicorn"}))
    application = type("A", (), {"base_path": lambda self, *p: str(root.joinpath(*p))})()
    assert read_state(application) is None and not state.exists()


async def test_status_reports_an_unreachable_server(tmp_path):
    from kitsune.foundation import Application
    from kitsune.octane import OctaneServiceProvider

    root = tmp_path / "p"
    (root / "storage" / "logs").mkdir(parents=True)
    app = Application.configure(root).with_config({"session.driver": "array"}).create()
    app.register(OctaneServiceProvider)
    (root / "storage" / "logs" / "octane-server-state.json").write_text(json.dumps({"pid": os.getpid(), "host": "127.0.0.1", "port": _free_port(), "workers": 2, "server": "uvicorn"}))
    out = Output(io.StringIO(), colour=False)
    assert await app.make("console").run(["octane:status"], out) == 0 and "not accepting connections" in out.stream.getvalue()
