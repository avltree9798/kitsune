"""Envoy: run tasks on remote servers over SSH (or on this machine), defined in an ``Envoyfile.py``.

    from kitsune.envoy import servers, task, story, setup, before, error

    servers(web=["deploy@web1.example.com", "deploy@web2.example.com:2222"], local="localhost")

    @setup
    def variables(env):
        env.path = "/var/www/app"

    @task(on="web", parallel=True)
    def pull(env):
        return f"cd {env.path} && git pull origin {env.branch}"

    @task(on="web")
    def migrate(env):
        return [f"cd {env.path}", "python shokunin migrate --force"]

    @story
    def deploy():
        return ["pull", "migrate"]

Run it with ``shokunin envoy:run deploy branch=main`` (``--pretend`` prints the scripts instead). A task returns a script as text or as a list of lines;
the first failing script stops the run, and the exit code is that script's.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import runpy
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_CURRENT: contextvars.ContextVar["Envoyfile | None"] = contextvars.ContextVar("envoyfile", default=None)


class EnvoyError(RuntimeError):
    pass


class Variables:
    """What tasks read: the ``name=value`` arguments of the command and whatever ``@setup`` assigned. Unknown names are an error, not an empty string."""

    def __init__(self, values: dict[str, Any] | None = None) -> None:
        self.__dict__["_values"] = dict(values or {})

    def __getattr__(self, name: str) -> Any:
        try:
            return self.__dict__["_values"][name]
        except KeyError:
            raise EnvoyError(f"The variable [{name}] is not set: pass it as `{name}=value` or assign it in a @setup function.") from None

    def __setattr__(self, name: str, value: Any) -> None:
        self.__dict__["_values"][name] = value

    def __contains__(self, name: str) -> bool:
        return name in self.__dict__["_values"]

    def get(self, name: str, default: Any = None) -> Any:
        return self.__dict__["_values"].get(name, default)

    def all(self) -> dict[str, Any]:
        return dict(self.__dict__["_values"])


@dataclass
class Task:
    name: str
    function: Callable[..., Any]
    on: str | list[str] | None = None
    parallel: bool = False
    confirm: str | None = None


@dataclass
class Envoyfile:
    servers: dict[str, list[str]] = field(default_factory=dict)
    tasks: dict[str, Task] = field(default_factory=dict)
    stories: dict[str, Callable[[], list[str]]] = field(default_factory=dict)
    setups: list[Callable[..., Any]] = field(default_factory=list)
    hooks: dict[str, list[Callable[..., Any]]] = field(default_factory=lambda: {"before": [], "after": [], "success": [], "error": [], "finished": []})


def _current() -> Envoyfile:
    current = _CURRENT.get()
    if current is None:
        raise EnvoyError("Envoy declarations (servers, task, story...) only work inside an Envoyfile that Envoy is loading.")
    return current


def servers(**hosts: str | list[str]) -> None:
    """``servers(web=["user@host"], local="localhost")``."""
    _current().servers.update({name: [value] if isinstance(value, str) else list(value) for name, value in hosts.items()})


def task(function: Callable[..., Any] | None = None, *, on: str | list[str] | None = None, parallel: bool = False, confirm: str | None = None) -> Any:
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        _current().tasks[fn.__name__] = Task(fn.__name__, fn, on, parallel, confirm)
        return fn

    return register(function) if function is not None else register


def story(function: Callable[[], list[str]]) -> Callable[[], list[str]]:
    _current().stories[function.__name__] = function
    return function


def setup(function: Callable[..., Any]) -> Callable[..., Any]:
    _current().setups.append(function)
    return function


def _hook(kind: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(function: Callable[..., Any]) -> Callable[..., Any]:
        _current().hooks[kind].append(function)
        return function

    return register


before, after, success, error, finished = (_hook(k) for k in ("before", "after", "success", "error", "finished"))


def load(path: str | Path) -> Envoyfile:
    file = Path(path)
    if not file.is_file():
        raise EnvoyError(f"There is no Envoyfile at [{file}]. Create one with `shokunin envoy:init`.")
    definition = Envoyfile()
    token = _CURRENT.set(definition)
    try:
        runpy.run_path(str(file), run_name="envoyfile")
    finally:
        _CURRENT.reset(token)
    return definition


@dataclass
class Result:
    server: str
    task: str
    code: int


class Runner:
    def __init__(self, definition: Envoyfile, variables: dict[str, Any] | None = None, pretend: bool = False, output: Callable[[str], None] = print,
                 ssh: dict[str, Any] | None = None, confirm: Callable[[str], bool] | None = None) -> None:
        self.definition, self.pretend, self.output = definition, pretend, output
        self.env = Variables(variables)
        self.ssh = ssh or {}
        self.confirm = confirm
        self.results: list[Result] = []

    # -- planning -------------------------------------------------------------------------------------------------------------------------------------
    def plan(self, name: str) -> list[Task]:
        """The tasks to run for ``name``: a task itself, or the tasks of a story in order (stories may use other stories)."""
        if name in self.definition.stories:
            names = self.definition.stories[name]()
            if not isinstance(names, (list, tuple)):
                raise EnvoyError(f"The story [{name}] must return a list of task names.")
            tasks: list[Task] = []
            for entry in names:
                tasks.extend(self.plan(str(entry)))
            return tasks
        if name in self.definition.tasks:
            return [self.definition.tasks[name]]
        raise EnvoyError(f"There is no task or story named [{name}].")

    def hosts(self, task: Task) -> list[tuple[str, str]]:
        names = [task.on] if isinstance(task.on, str) else list(task.on or [])
        if not names:
            return [("local", "localhost")]
        out: list[tuple[str, str]] = []
        for name in names:
            if name in self.definition.servers:
                out.extend((name, host) for host in self.definition.servers[name])
            else:
                raise EnvoyError(f"The task [{task.name}] runs on [{name}], which is not a declared server.")
        return out

    @staticmethod
    def script_of(task: Task, env: Variables) -> str:
        result = task.function(env) if inspect.signature(task.function).parameters else task.function()
        if isinstance(result, (list, tuple)):
            result = "\n".join(str(line) for line in result)
        if not isinstance(result, str):
            raise EnvoyError(f"The task [{task.name}] must return a script (text or a list of lines).")
        return result.strip() + "\n"

    # -- running ---------------------------------------------------------------------------------------------------------------------------------------
    async def run(self, name: str) -> int:
        for function in self.definition.setups:
            function(self.env)
        tasks = self.plan(name)
        code = 0
        try:
            for item in tasks:
                if item.confirm and not self.pretend and not (self.confirm and self.confirm(item.confirm)):
                    self.output(f"Skipped [{item.name}]: not confirmed.")
                    continue
                self._call("before", item.name)
                code = await self._execute(item)
                self._call("after", item.name)
                if code != 0:
                    self._call("error", item.name, code)
                    return code
            self._call("success")
            return 0
        finally:
            self._call("finished", code)

    def _call(self, kind: str, *arguments: Any) -> None:
        for function in self.definition.hooks[kind]:
            parameters = len(inspect.signature(function).parameters)
            function(*arguments[:parameters]) if parameters else function()

    async def _execute(self, item: Task) -> int:
        script = self.script_of(item, self.env)
        targets = self.hosts(item)
        if self.pretend:
            for _, host in targets:
                self.output(f"[{host}]: {script.rstrip()}")
            return 0
        if item.parallel:
            codes = await asyncio.gather(*[self._on(host, item.name, script) for _, host in targets])
            return next((c for c in codes if c != 0), 0)
        for _, host in targets:
            code = await self._on(host, item.name, script)
            if code != 0:
                return code
        return 0

    async def _on(self, host: str, task: str, script: str) -> int:
        code = await (self._local(host, script) if host.split("@")[-1].split(":")[0] in LOCAL_HOSTS and "@" not in host else self._remote(host, script))
        self.results.append(Result(host, task, code))
        return code

    def _emit(self, host: str, text: str) -> None:
        for line in text.splitlines():
            self.output(f"[{host}]: {line}")

    async def _local(self, host: str, script: str) -> int:
        process = await asyncio.create_subprocess_exec("bash", "-c", script, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await process.communicate()
        self._emit(host, out.decode("utf-8", "replace"))
        return process.returncode or 0

    async def _remote(self, host: str, script: str) -> int:
        import asyncssh

        user, _, rest = host.rpartition("@")
        name, _, port = rest.partition(":")
        options: dict[str, Any] = {"host": name, "port": int(port) if port else int(self.ssh.get("port", 22)), "username": user or self.ssh.get("username"),
                                   "client_keys": self.ssh.get("client_keys"), "password": self.ssh.get("password")}
        if "known_hosts" in self.ssh:                                         # absent: asyncssh checks ~/.ssh/known_hosts, as ssh does
            options["known_hosts"] = self.ssh["known_hosts"]
        try:
            async with asyncssh.connect(**{k: v for k, v in options.items() if v is not None or k == "known_hosts"}) as connection:
                result = await connection.run(f"bash -c {shlex.quote(script)}", check=False)
        except (OSError, asyncssh.Error) as exc:
            self._emit(host, f"SSH failed: {exc}")
            return 255
        self._emit(host, str(result.stdout or "") + str(result.stderr or ""))
        return int(result.exit_status or 0)


STARTER = '''from kitsune.envoy import before, error, servers, setup, story, task

servers(local="localhost")                      # servers(web=["deploy@web1.example.com"]) to run over SSH


@setup
def variables(env):
    env.greeting = env.get("greeting", "Hello")


@task
def hello(env):
    return f"echo {env.greeting} from Envoy"


@story
def all():
    return ["hello"]
'''


def commands() -> list[type]:
    from kitsune.console.command import Command

    class EnvoyRun(Command):
        signature = "envoy:run {task : The task or story} {vars?* : name=value variables for the tasks} {--path=Envoyfile.py : The Envoyfile} {--pretend : Show the scripts without running them} {--force : Do not ask for confirmation}"
        description = "Run a task or story from the Envoyfile"
        boots_services = False

        async def handle(self) -> int:
            variables: dict[str, Any] = {}
            for item in self.argument("vars") or []:
                key, sep, value = str(item).partition("=")
                if not sep or not key:
                    self.error(f"Variables look like name=value, not [{item}].")
                    return 1
                variables[key] = value
            try:
                definition = load(self.app.base_path(self.option("path")))
                config = self.app.make("config").get("envoy.ssh", {}) or {}
                runner = Runner(definition, variables, bool(self.option("pretend")), self.line, config, lambda message: bool(self.option("force")))
                return await runner.run(str(self.argument("task")))
            except EnvoyError as exc:
                self.error(str(exc))
                return 1

    class EnvoyTasks(Command):
        signature = "envoy:tasks {--path=Envoyfile.py : The Envoyfile}"
        description = "List the servers, tasks and stories in the Envoyfile"
        boots_services = False

        async def handle(self) -> int:
            try:
                definition = load(self.app.base_path(self.option("path")))
            except EnvoyError as exc:
                self.error(str(exc))
                return 1
            for name, hosts in definition.servers.items():
                self.line(f"server  {name}: {', '.join(hosts)}")
            for name, item in definition.tasks.items():
                self.line(f"task    {name}" + (f"  on {item.on}" if item.on else "") + ("  (parallel)" if item.parallel else ""))
            for name in definition.stories:
                self.line(f"story   {name}: {', '.join(definition.stories[name]())}")
            return 0

    class EnvoyInit(Command):
        signature = "envoy:init {--force : Overwrite an existing Envoyfile}"
        description = "Create a starter Envoyfile.py"
        boots_services = False

        async def handle(self) -> int:
            target = Path(self.app.base_path("Envoyfile.py"))
            if target.exists() and not self.option("force"):
                self.error("Envoyfile.py already exists.")
                return 1
            target.write_text(STARTER)
            self.info("Envoyfile.py created successfully.")
            return 0

    return [EnvoyRun, EnvoyTasks, EnvoyInit]


__all__ = ["EnvoyError", "Envoyfile", "Runner", "Variables", "after", "before", "error", "finished", "load", "servers", "setup", "story", "success", "task"]
