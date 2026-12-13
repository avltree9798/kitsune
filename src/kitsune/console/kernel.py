"""The console kernel: command registry, discovery and dispatch."""

from __future__ import annotations

import asyncio
import difflib
import importlib.util
import inspect
import io
import sys
import time
from pathlib import Path
from typing import Any, Callable

from kitsune.console.command import Command, InputError, Output
from kitsune.support.taps import Taps


class ClosureCommand(Command):
    def __init__(self, signature: str, callback: Callable[..., Any], description: str = "") -> None:
        self.signature = signature
        self.description = description
        super().__init__()
        self.callback = callback

    def purpose(self, description: str) -> "ClosureCommand":
        self.description = description
        return self

    async def handle(self) -> int | None:
        params = inspect.signature(self.callback).parameters
        kwargs: dict[str, Any] = {}
        for name in params:
            if name == "command":
                kwargs[name] = self
            elif name in self._args:
                kwargs[name] = self._args[name]
            elif name in self._opts:
                kwargs[name] = self._opts[name]
        out = self.callback(**kwargs)
        return await out if inspect.isawaitable(out) else out


class ConsoleKernel:
    taps = Taps()          # (name, arguments, options, exit code, milliseconds): finished commands, for recording tools such as Telescope

    def __init__(self, app: Any) -> None:
        self.app = app
        self.commands: dict[str, Command] = {}
        self._loaded = False

    # -- registration -----------------------------------------------------------------------
    def register(self, command: Command | type[Command]) -> Command:
        cmd = self.app.make(command) if inspect.isclass(command) else command
        cmd.app, cmd.kernel = self.app, self
        self.commands[cmd.name] = cmd
        return cmd

    def command(self, signature: str, callback: Callable[..., Any] | None = None, description: str = "") -> Any:
        """``Shokunin.command('greet {name}', fn)`` or as a decorator."""
        if callback is None:
            def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
                self.register(ClosureCommand(signature, fn, description or (fn.__doc__ or "").strip()))
                return fn
            return deco
        return self.register(ClosureCommand(signature, callback, description))

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        from kitsune.console.commands import BUILTIN

        for cls in BUILTIN:
            self.register(cls)
        for cls in [*self.app.make("_builder.commands"), *self.app.extra_commands]:
            self.register(cls)
        self._discover(Path(self.app.app_path("console", "commands")))
        routes = (self.app.route_files or {}).get("commands")
        if routes and Path(self.app.base_path(routes)).is_file():
            import runpy

            runpy.run_path(self.app.base_path(routes))

    def _discover(self, directory: Path) -> None:
        if not directory.is_dir():
            return
        for file in sorted(directory.glob("*.py")):
            if file.name.startswith("_"):
                continue
            spec = importlib.util.spec_from_file_location(f"_kitsune_cmd_{file.stem}", file)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for obj in vars(module).values():
                if inspect.isclass(obj) and issubclass(obj, Command) and obj is not Command and obj.signature and obj.__module__ == module.__name__:
                    self.register(obj)

    # -- running ----------------------------------------------------------------------------------
    def all(self) -> dict[str, Command]:
        self._load()
        return self.commands

    def find(self, name: str) -> Command | None:
        return self.all().get(name)

    async def call(self, name: str, args: dict[str, Any] | None = None, options: dict[str, Any] | None = None, out: Output | None = None) -> int:
        """Run a command programmatically (``await Shokunin.call('migrate', options={'seed': True})``)."""
        cmd = self.find(name)
        if cmd is None:
            raise KeyError(f"Command [{name}] is not defined.")
        cmd.out = out or Output(io.StringIO())
        cmd.set_input(args, options)
        code = await cmd.handle()
        return int(code or 0)

    async def run(self, argv: list[str], out: Output | None = None) -> int:
        out = out or Output()
        name = argv[0] if argv else "list"
        rest = argv[1:]
        cmd = self.find(name)
        if cmd is None:
            out.write(out.styled(f'Command "{name}" is not defined.', "1;37;41"))
            near = difflib.get_close_matches(name, list(self.commands), n=3, cutoff=0.5)
            if near:
                out.write("\nDid you mean one of these?\n    " + "\n    ".join(near))
            return 1
        cmd.out = out
        if "--help" in rest or "-h" in rest:
            self._help(cmd, out)
            return 0
        try:
            cmd.parse(rest)
        except InputError as exc:
            out.write(out.styled(str(exc), "1;37;41"))
            return 1
        started_here = cmd.boots_services and not self.app._started      # only shut down what *we* started
        began = time.perf_counter()
        code: Any = None
        try:
            if cmd.boots_services:
                await self.app.ensure_started()
            code = await cmd.handle()
        finally:
            if ConsoleKernel.taps:
                await ConsoleKernel.taps.emit(name, cmd.arguments(), cmd.options(), int(code or 0), (time.perf_counter() - began) * 1000)
            if started_here:
                await self.app.shutdown()
        return int(code or 0)

    def main(self, argv: list[str] | None = None) -> int:
        argv = list(sys.argv[1:] if argv is None else argv)
        self.app.console_mode = True
        name = argv[0] if argv else "list"
        cmd = self.find(name)
        if cmd is not None and cmd.own_loop:
            cmd.out = Output()
            try:
                cmd.parse(argv[1:])
            except InputError as exc:
                cmd.out.write(str(exc))
                return 1
            return int(cmd.handle() or 0)  # type: ignore[arg-type]
        return asyncio.run(self.run(argv))

    @staticmethod
    def _help(cmd: Command, out: Output) -> None:
        out.write(out.styled("Description:", "33"))
        out.write(f"  {cmd.description}\n")
        usage = cmd.name
        usage += "".join(f" <{a.name}>" if a.required else f" [<{a.name}>]" for a in cmd.definition.arguments)
        out.write(out.styled("Usage:", "33"))
        out.write(f"  {usage}  [options]\n")
        if cmd.definition.arguments:
            out.write(out.styled("Arguments:", "33"))
            for a in cmd.definition.arguments:
                out.write(f"  {out.styled(a.name.ljust(18), '32')} {a.description}")
            out.write("")
        if cmd.definition.options:
            out.write(out.styled("Options:", "33"))
            for o in cmd.definition.options:
                flag = (f"-{o.shortcut}, " if o.shortcut else "    ") + f"--{o.name}" + ("=VALUE" if o.accepts_value else "")
                out.write(f"  {out.styled(flag.ljust(26), '32')} {o.description}")
