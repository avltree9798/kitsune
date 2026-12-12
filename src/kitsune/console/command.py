"""Console commands with Laravel-style signatures: ``"make:model {name} {--m|migration} {--table=}"``."""

from __future__ import annotations

import getpass
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, TextIO


@dataclass
class Argument:
    name: str
    required: bool = True
    array: bool = False
    default: Any = None
    description: str = ""


@dataclass
class Option:
    name: str
    shortcut: str | None = None
    accepts_value: bool = False
    array: bool = False
    default: Any = None
    description: str = ""


@dataclass
class Definition:
    name: str = ""
    arguments: list[Argument] = field(default_factory=list)
    options: list[Option] = field(default_factory=list)


class InputError(Exception):
    pass


_TOKEN = re.compile(r"\{\s*(.*?)\s*\}")


def parse_signature(signature: str) -> Definition:
    signature = signature.strip()
    name = re.split(r"\s", signature, maxsplit=1)[0]
    d = Definition(name=name)
    for raw in _TOKEN.findall(signature):
        spec, _, description = raw.partition(" : ")
        spec, description = spec.strip(), description.strip()
        if spec.startswith("--"):
            body = spec[2:]
            shortcut = None
            if "|" in body:
                shortcut, body = body.split("|", 1)
            accepts, array, default = False, False, None
            if "=" in body:
                body, _, default = body.partition("=")
                accepts = True
                if default == "*":
                    array, default = True, []
                elif default == "":
                    default = None
            d.options.append(Option(body, shortcut, accepts, array, default if accepts else False, description))
        else:
            required, array, default = True, False, None
            if spec.endswith("*"):
                array, spec = True, spec[:-1]
            if spec.endswith("?"):
                required, spec = False, spec[:-1]
            if "=" in spec:
                spec, _, default = spec.partition("=")
                required = False
            d.arguments.append(Argument(spec, required, array, [] if array else default, description))
    return d


class Output:
    def __init__(self, stream: TextIO | None = None, colour: bool | None = None) -> None:
        self.stream = stream or sys.stdout
        isatty = getattr(self.stream, "isatty", lambda: False)()
        self.colour = (isatty and "NO_COLOR" not in os.environ) if colour is None else colour

    def write(self, text: str = "") -> None:
        self.stream.write(text + "\n")

    def styled(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.colour else text


class Command:
    signature: str = ""
    description: str = ""
    hidden: bool = False
    boots_services: bool = True   # connect the database etc. before handle()
    own_loop: bool = False        # run handle() outside the asyncio loop (e.g. `serve`)

    def __init__(self) -> None:
        self.app: Any = None
        self.kernel: Any = None
        self.out: Output = Output()
        self._args: dict[str, Any] = {}
        self._opts: dict[str, Any] = {}
        self.definition = parse_signature(self.signature) if self.signature else Definition()

    @property
    def name(self) -> str:
        return self.definition.name

    async def handle(self) -> int | None:  # pragma: no cover - overridden
        raise NotImplementedError

    # -- input ----------------------------------------------------------------------------
    def argument(self, name: str) -> Any:
        return self._args.get(name)

    def arguments(self) -> dict[str, Any]:
        return dict(self._args)

    def option(self, name: str) -> Any:
        return self._opts.get(name)

    def options(self) -> dict[str, Any]:
        return dict(self._opts)

    def parse(self, argv: list[str]) -> None:
        d = self.definition
        opts: dict[str, Any] = {o.name: (list(o.default) if o.array else o.default) for o in d.options}
        by_long = {o.name: o for o in d.options}
        by_short = {o.shortcut: o for o in d.options if o.shortcut}
        positional: list[str] = []
        i = 0
        while i < len(argv):
            tok = argv[i]
            if tok == "--":
                positional.extend(argv[i + 1:])
                break
            if tok.startswith("--"):
                key, eq, val = tok[2:].partition("=")
                opt = by_long.get(key)
                if opt is None:
                    raise InputError(f'The "--{key}" option does not exist.')
                if opt.accepts_value:
                    if not eq:
                        i += 1
                        if i >= len(argv):
                            raise InputError(f'The "--{key}" option requires a value.')
                        val = argv[i]
                    self._set_opt(opts, opt, val)
                else:
                    if eq:
                        raise InputError(f'The "--{key}" option does not accept a value.')
                    opts[key] = True
            elif tok.startswith("-") and len(tok) > 1 and not tok[1:].lstrip("-").isdigit():
                chars = tok[1:]
                for j, ch in enumerate(chars):
                    opt = by_short.get(ch)
                    if opt is None:
                        raise InputError(f'The "-{ch}" option does not exist.')
                    if opt.accepts_value:
                        rest = chars[j + 1:]
                        if rest.startswith("="):
                            rest = rest[1:]
                        if not rest:
                            i += 1
                            if i >= len(argv):
                                raise InputError(f'The "-{ch}" option requires a value.')
                            rest = argv[i]
                        self._set_opt(opts, opt, rest)
                        break
                    opts[opt.name] = True
            else:
                positional.append(tok)
            i += 1

        args: dict[str, Any] = {}
        pos = list(positional)
        for a in d.arguments:
            if a.array:
                args[a.name] = pos
                pos = []
            elif pos:
                args[a.name] = pos.pop(0)
            elif a.required:
                raise InputError(f'Not enough arguments (missing: "{a.name}").')
            else:
                args[a.name] = a.default
        if pos:
            raise InputError(f'Too many arguments, expected arguments "{" ".join(a.name for a in d.arguments)}".')
        self._args, self._opts = args, opts

    @staticmethod
    def _set_opt(opts: dict[str, Any], opt: Option, val: str) -> None:
        if opt.array:
            opts[opt.name] = list(opts.get(opt.name) or []) + [val]
        else:
            opts[opt.name] = val

    def set_input(self, args: dict[str, Any] | None = None, options: dict[str, Any] | None = None) -> None:
        """Programmatic input (used by ``call()`` and tests); option keys may be given with or without ``--``."""
        self._args = {a.name: (args or {}).get(a.name, a.default) for a in self.definition.arguments}
        merged = {o.name: (list(o.default) if o.array else o.default) for o in self.definition.options}
        for k, v in (options or {}).items():
            merged[k.lstrip("-")] = v
        self._opts = merged

    # -- output ---------------------------------------------------------------------------------
    def line(self, text: str = "") -> None:
        self.out.write(text)

    def info(self, text: str) -> None:
        self.out.write(self.out.styled(text, "32"))

    def comment(self, text: str) -> None:
        self.out.write(self.out.styled(text, "33"))

    def warn(self, text: str) -> None:
        self.out.write(self.out.styled(text, "1;33"))

    def error(self, text: str) -> None:
        self.out.write(self.out.styled(text, "1;37;41") if self.out.colour else f"ERROR  {text}")

    def newline(self, count: int = 1) -> None:
        for _ in range(count):
            self.out.write("")

    def table(self, headers: list[str], rows: list[list[Any]]) -> None:
        rows_s = [[str(c) for c in r] for r in rows]
        widths = [max(len(h), *(len(r[i]) for r in rows_s)) if rows_s else len(h) for i, h in enumerate(headers)]
        sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
        fmt = lambda cells: "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths)) + " |"  # noqa: E731
        self.out.write(sep)
        self.out.write(fmt(headers))
        self.out.write(sep)
        for r in rows_s:
            self.out.write(fmt(r))
        self.out.write(sep)

    # -- prompts ----------------------------------------------------------------------------------
    def ask(self, question: str, default: str | None = None) -> str | None:
        suffix = f" [{default}]" if default else ""
        ans = input(f"{question}{suffix}: ").strip()
        return ans or default

    def secret(self, question: str) -> str:
        return getpass.getpass(f"{question}: ")

    def confirm(self, question: str, default: bool = False) -> bool:
        ans = input(f"{question} (yes/no) [{'yes' if default else 'no'}]: ").strip().lower()
        return default if not ans else ans in ("y", "yes")

    def choice(self, question: str, choices: list[str], default: str | None = None) -> str:
        for i, c in enumerate(choices):
            self.out.write(f"  [{i}] {c}")
        ans = input(f"{question} [{default if default is not None else ''}]: ").strip()
        if not ans and default is not None:
            return default
        return choices[int(ans)] if ans.isdigit() and int(ans) < len(choices) else ans

    async def call(self, name: str, args: dict[str, Any] | None = None, options: dict[str, Any] | None = None) -> int:
        return await self.kernel.call(name, args, options, out=self.out)
