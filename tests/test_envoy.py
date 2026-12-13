"""Envoy: an Envoyfile's tasks and stories, run locally and over real SSH (an asyncssh server that executes what it is sent)."""
import asyncio
import io
import threading

import pytest

from kitsune.console.command import Output
from kitsune.envoy import EnvoyError, Envoyfile, Runner, Variables, load
from kitsune.foundation import Application


@pytest.fixture(scope="module")
def ssh_server(tmp_path_factory):
    import asyncssh

    host_key = asyncssh.generate_private_key("ssh-ed25519")
    ready, state = threading.Event(), {}

    class Server(asyncssh.SSHServer):
        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return (username, password) == ("deploy", "secret")

    async def handle(process):
        child = await asyncio.create_subprocess_shell(process.command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await child.communicate()
        process.stdout.write(out.decode())
        process.stderr.write(err.decode())
        process.exit(child.returncode)

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncssh.listen("127.0.0.1", 0, server_factory=Server, server_host_keys=[host_key], process_factory=handle))
        state.update(port=server.sockets[0].getsockname()[1], loop=loop, server=server)
        ready.set()
        loop.run_forever()

    threading.Thread(target=run, daemon=True).start()
    assert ready.wait(10)
    yield {"port": state["port"], "known_hosts": ([host_key.convert_to_public()], [], []), "password": "secret"}
    state["loop"].call_soon_threadsafe(state["loop"].stop)


@pytest.fixture
def envoyfile(tmp_path):
    def write(source: str):
        path = tmp_path / "Envoyfile.py"
        path.write_text(source)
        return load(path)

    return write


async def test_tasks_stories_variables_and_hooks_locally(envoyfile):
    definition = envoyfile('''
from kitsune.envoy import servers, task, story, setup, before, after, success, error, finished
LOG = []
servers(local="localhost", web=["a@h1", "b@h2:2222"])

@setup
def variables(env):
    env.greeting = env.get("greeting", "Hello")

@task
def hello(env):
    return f"echo {env.greeting} {env.name}"

@task(on="local")
def lines():
    return ["echo one", "echo two"]

@task(on=["local"], parallel=True)
def parallel(env):
    return "echo parallel"

@story
def all():
    return ["hello", "lines", "parallel"]

@story
def nested():
    return ["all", "hello"]

@before
def b(task_name): LOG.append(("before", task_name))
@after
def a(task_name, env=None): LOG.append(("after", task_name))
@success
def s(): LOG.append("success")
@error
def e(task_name, code): LOG.append(("error", task_name, code))
@finished
def f(code): LOG.append(("finished", code))
''')
    output = []
    runner = Runner(definition, {"name": "world"}, output=output.append)
    assert await runner.run("all") == 0
    assert output == ["[localhost]: Hello world", "[localhost]: one", "[localhost]: two", "[localhost]: parallel"]
    log = definition.hooks["before"][0].__globals__["LOG"]
    assert log[0] == ("before", "hello") and "success" in log and log[-1] == ("finished", 0) and ("after", "parallel") in log
    assert [(r.server, r.task, r.code) for r in runner.results][:2] == [("localhost", "hello", 0), ("localhost", "lines", 0)]
    assert [t.name for t in Runner(definition).plan("nested")] == ["hello", "lines", "parallel", "hello"]
    pretend = []
    assert await Runner(definition, {"name": "x"}, pretend=True, output=pretend.append).run("hello") == 0 and pretend == ["[localhost]: echo Hello x"]
    with pytest.raises(EnvoyError, match="no task or story"):
        Runner(definition).plan("nope")
    with pytest.raises(EnvoyError, match="not set"):
        await Runner(definition, {}, output=output.append).run("hello")
    assert Runner(definition, {"x": 1}).env.all() == {"x": 1} and "x" in Runner(definition, {"x": 1}).env


async def test_failures_stop_the_run_and_report(envoyfile):
    definition = envoyfile('''
from kitsune.envoy import task, story, error, success, finished
LOG = []

@task
def good(): return "echo fine"

@task
def bad(): return "echo broken; exit 3"

@task
def never(): return "echo not reached"

@story
def run(): return ["good", "bad", "never"]

@error
def e(task_name, code): LOG.append((task_name, code))
@success
def s(): LOG.append("success")
@finished
def f(): LOG.append("done")
''')
    output = []
    assert await Runner(definition, output=output.append).run("run") == 3
    log = definition.hooks["error"][0].__globals__["LOG"]
    assert output == ["[localhost]: fine", "[localhost]: broken"] and log == [("bad", 3), "done"]


async def test_confirmation_and_validation(envoyfile):
    definition = envoyfile('''
from kitsune.envoy import task, servers

@task(confirm="Really?")
def risky(): return "echo risky"

@task(on="ghost")
def lost(): return "echo x"

@task
def odd(): return 5

@task
def odd_story_helper(): return "echo"
''')
    output = []
    assert await Runner(definition, output=output.append).run("risky") == 0 and output == ["Skipped [risky]: not confirmed."]
    output.clear()
    assert await Runner(definition, output=output.append, confirm=lambda message: message == "Really?").run("risky") == 0 and output == ["[localhost]: risky"]
    output.clear()
    assert await Runner(definition, pretend=True, output=output.append).run("risky") == 0 and output == ["[localhost]: echo risky"]
    with pytest.raises(EnvoyError, match="not a declared server"):
        await Runner(definition, output=output.append).run("lost")
    definition.stories["broken"] = lambda: "not a list"
    with pytest.raises(EnvoyError, match="must return a list"):
        Runner(definition).plan("broken")
    with pytest.raises(EnvoyError, match="must return a script"):
        await Runner(definition, output=output.append).run("odd")


async def test_tasks_run_over_ssh(envoyfile, ssh_server):
    definition = envoyfile(f'''
from kitsune.envoy import servers, task, story
servers(web=["deploy@127.0.0.1:{ssh_server['port']}"], pair=["deploy@127.0.0.1:{ssh_server['port']}", "deploy@localhost:{ssh_server['port']}"])

@task(on="web")
def uname(): return "echo remote; echo problem >&2"

@task(on="pair", parallel=True)
def both(): return "echo together"

@task(on="web")
def fail(): return "exit 7"
''')
    ssh = {"known_hosts": ssh_server["known_hosts"], "password": ssh_server["password"]}
    output = []
    assert await Runner(definition, output=output.append, ssh=ssh).run("uname") == 0
    assert "[deploy@127.0.0.1:%d]: remote" % ssh_server["port"] in output and any("problem" in line for line in output)
    output.clear()
    assert await Runner(definition, output=output.append, ssh=ssh).run("both") == 0 and len([line for line in output if "together" in line]) == 2
    assert await Runner(definition, output=[].append, ssh=ssh).run("fail") == 7
    wrong = {"known_hosts": ssh_server["known_hosts"], "password": "wrong"}
    output.clear()
    assert await Runner(definition, output=output.append, ssh=wrong).run("uname") == 255 and "SSH failed" in output[0]
    unverified = {"password": ssh_server["password"], "port": ssh_server["port"]}               # no known_hosts: the host key is checked against ~/.ssh/known_hosts, so this fails
    output.clear()
    definition.servers["bare"] = ["deploy@127.0.0.1"]
    definition.tasks["bare_task"] = definition.tasks["uname"].__class__("bare_task", lambda: "echo x", "bare")
    assert await Runner(definition, output=output.append, ssh=unverified).run("bare_task") == 255 and "SSH failed" in output[0]


async def test_the_commands(tmp_path, envoyfile):
    root = tmp_path / "proj"
    root.mkdir()
    app = Application.configure(root).with_config({"session.driver": "array"}).create()

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    assert (await run("envoy:run", "hello"))[0] == 1
    assert (await run("envoy:tasks"))[0] == 1
    code, out = await run("envoy:init")
    assert code == 0 and (root / "Envoyfile.py").is_file() and (await run("envoy:init"))[0] == 1 and (await run("envoy:init", "--force"))[0] == 0
    code, out = await run("envoy:run", "all", "greeting=Hi")
    assert code == 0 and "Hi from Envoy" in out
    assert "Hello from Envoy" in (await run("envoy:run", "hello"))[1]
    assert "echo Hello from Envoy" in (await run("envoy:run", "hello", "--pretend"))[1]
    assert (await run("envoy:run", "hello", "novalue"))[0] == 1 and (await run("envoy:run", "nope"))[0] == 1
    code, out = await run("envoy:tasks")
    assert code == 0 and "server  local: localhost" in out and "task    hello" in out and "story   all: hello" in out
    (root / "Other.py").write_text("from kitsune.envoy import task, servers\nservers(a='localhost')\n@task(on='a', parallel=True)\ndef t(): return 'true'\n")
    assert "(parallel)" in (await run("envoy:tasks", "--path=Other.py"))[1] and (await run("envoy:run", "t", "--path=Other.py", "--force"))[0] == 0
    (root / "Confirm.py").write_text("from kitsune.envoy import task\n@task(confirm='sure?')\ndef c(): return 'echo yes'\n")
    assert "Skipped" in (await run("envoy:run", "c", "--path=Confirm.py"))[1] and "yes" in (await run("envoy:run", "c", "--path=Confirm.py", "--force"))[1]


def test_declarations_need_an_envoyfile_and_variables_are_strict():
    from kitsune.envoy import servers, task

    with pytest.raises(EnvoyError, match="only work inside an Envoyfile"):
        servers(a="b")
    with pytest.raises(EnvoyError, match="only work"):
        task(lambda: "x")
    variables = Variables({"a": 1})
    variables.b = 2
    assert variables.a == 1 and variables.get("b") == 2 and variables.get("c", "d") == "d"
    with pytest.raises(EnvoyError):
        variables.c
    assert isinstance(Envoyfile().hooks, dict)
