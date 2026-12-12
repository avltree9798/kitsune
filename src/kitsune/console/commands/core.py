"""Core utility commands."""

from __future__ import annotations

import base64
import os
import random
import re
import secrets
import subprocess
import sys
from pathlib import Path

from kitsune.console.command import Command

PROVERBS = [
    ("七転び八起き", "Nana korobi ya oki", "Fall seven times, stand up eight."),
    ("急がば回れ", "Isogaba maware", "If you are in a hurry, take the long way round."),
    ("石の上にも三年", "Ishi no ue ni mo san nen", "Even a stone becomes warm if you sit on it for three years."),
    ("猿も木から落ちる", "Saru mo ki kara ochiru", "Even monkeys fall from trees."),
    ("花より団子", "Hana yori dango", "Dumplings over flowers — substance over style."),
    ("案ずるより産むが易し", "Anzuru yori umu ga yasushi", "Giving birth is easier than worrying about it."),
    ("継続は力なり", "Keizoku wa chikara nari", "Continuing is power."),
    ("一期一会", "Ichigo ichie", "One time, one meeting — treasure every encounter."),
]


class ListCommand(Command):
    signature = "list"
    description = "List all available commands"
    boots_services = False

    async def handle(self) -> int:
        from kitsune.foundation.application import VERSION

        name = self.app.make("config").get("app.name", "Kitsune")
        self.line(f"{self.out.styled(name, '32')} {self.out.styled('Shokunin', '33')} {VERSION}\n")
        self.line(self.out.styled("Usage:", "33"))
        self.line("  command [arguments] [options]\n")
        self.line(self.out.styled("Available commands:", "33"))
        groups: dict[str, list[Command]] = {}
        for cmd in sorted(self.kernel.all().values(), key=lambda c: c.name):
            if cmd.hidden:
                continue
            groups.setdefault(cmd.name.split(":")[0] if ":" in cmd.name else "", []).append(cmd)
        for group in sorted(groups):
            if group:
                self.line(self.out.styled(f" {group}", "33"))
            for c in groups[group]:
                self.line(f"  {self.out.styled(c.name.ljust(22), '32')} {c.description}")
        return 0


class AboutCommand(Command):
    signature = "about"
    description = "Display basic information about your application"
    boots_services = False

    async def handle(self) -> int:
        import pyloquent

        from kitsune.foundation.application import VERSION

        cfg = self.app.make("config")
        self.table(["Setting", "Value"], [
            ["Application", cfg.get("app.name")],
            ["Kitsune", VERSION],
            ["Python", sys.version.split()[0]],
            ["Pyloquent", pyloquent.__version__],
            ["Environment", cfg.get("app.env")],
            ["Debug", "ENABLED" if cfg.get("app.debug") else "OFF"],
            ["URL", cfg.get("app.url")],
            ["Database", cfg.get("database.default")],
            ["Cache", cfg.get("cache.default")],
            ["Session", cfg.get("session.driver")],
        ])
        return 0


class InspireCommand(Command):
    signature = "inspire"
    description = "Display an inspiring Japanese proverb"
    boots_services = False

    async def handle(self) -> int:
        kanji, romaji, meaning = random.choice(PROVERBS)
        self.line(f"\n  {self.out.styled(kanji, '1;32')}  {romaji}\n  {meaning}\n")
        return 0


class KeyGenerate(Command):
    signature = "key:generate {--show : Display the key instead of modifying files} {--force : Force the operation to run when in production}"
    description = "Set the application key"
    boots_services = False

    async def handle(self) -> int:
        key = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()
        if self.option("show"):
            self.comment(key)
            return 0
        env = Path(self.app.base_path(".env"))
        if not env.exists():
            example = Path(self.app.base_path(".env.example"))
            env.write_text(example.read_text() if example.exists() else "")
        text = env.read_text()
        if re.search(r"^APP_KEY=.+$", text, re.M) and not self.option("force"):
            self.error("An application key is already set. Use --force to overwrite it.")
            return 1
        if re.search(r"^APP_KEY=.*$", text, re.M):
            text = re.sub(r"^APP_KEY=.*$", lambda _m: f"APP_KEY={key}", text, flags=re.M)
        else:
            text = f"APP_KEY={key}\n" + text
        env.write_text(text)
        self.info("Application key set successfully.")
        return 0


class RouteList(Command):
    signature = "route:list {--method= : Filter by method} {--name= : Filter by route name} {--path= : Filter by path}"
    description = "List all registered routes"
    boots_services = False

    async def handle(self) -> int:
        rows = []
        for r in self.app.make("router").routes:
            methods = "|".join(m for m in r.methods if m != "HEAD" or r.methods == ["HEAD"])
            if self.option("method") and self.option("method").upper() not in r.methods:
                continue
            if self.option("name") and self.option("name") not in (r.name_ or ""):
                continue
            if self.option("path") and self.option("path") not in r.uri:
                continue
            act = r.action
            if isinstance(act, (tuple, list)):
                target = act[0] if isinstance(act[0], type) else type(act[0])
                action = f"{target.__name__}@{act[1]}"
            else:
                action = getattr(act, "__name__", type(act).__name__)
            rows.append([methods, r.uri, r.name_ or "", action, ",".join(str(m) if isinstance(m, str) else getattr(m, "__name__", "fn") for m in r.middleware_list)])
        self.table(["Method", "URI", "Name", "Action", "Middleware"], rows)
        self.line(f"\nShowing [{len(rows)}] routes")
        return 0


class ConfigShow(Command):
    signature = "config:show {key : The config key, e.g. database or app.name}"
    description = "Display configuration values"
    boots_services = False

    async def handle(self) -> int:
        import json

        value = self.app.make("config").get(self.argument("key"))
        self.line(json.dumps(value, indent=2, default=str))
        return 0


class Serve(Command):
    signature = "serve {--host=127.0.0.1 : The host address} {--port=8000 : The port} {--reload : Reload on code changes} {--app=bootstrap.app:app : The ASGI app import path}"
    description = "Serve the application on the uvicorn development server"
    boots_services = False
    own_loop = True

    def handle(self) -> int:  # type: ignore[override]
        import uvicorn

        base = self.app.base_path()
        os.chdir(base)
        if base not in sys.path:
            sys.path.insert(0, base)
        host, port = self.option("host"), int(self.option("port"))
        self.info(f"Kitsune 🦊 development server running on http://{host}:{port}  (Ctrl+C to stop)")
        uvicorn.run(self.option("app"), host=host, port=port, reload=bool(self.option("reload")),
                    reload_dirs=[base] if self.option("reload") else None, log_level="info")
        return 0


class TestCommand(Command):
    signature = "test {args?* : Arguments passed to pytest}"
    description = "Run the application tests (pytest); pass pytest options after --"
    boots_services = False

    async def handle(self) -> int:
        env = dict(os.environ, APP_ENV="testing")
        return subprocess.call([sys.executable, "-m", "pytest", *self.argument("args")], cwd=self.app.base_path(), env=env)


class Tinker(Command):
    signature = "tinker"
    description = "Interact with your application (a Python REPL with the app loaded)"
    boots_services = False
    own_loop = True

    def handle(self) -> int:  # type: ignore[override]
        import asyncio
        import code

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        run = loop.run_until_complete
        run(self.app.ensure_started())
        from kitsune import facades

        namespace = {"app": self.app, "run": run}
        namespace.update({n: getattr(facades, n) for n in facades.__all__})
        banner = "Kitsune tinker — `app`, the facades and `run(coroutine)` are available.\nExample: run(DB.table('users').count())"
        try:
            code.interact(banner=banner, local=namespace)
        finally:
            run(self.app.shutdown())
            loop.close()
        return 0


class Down(Command):
    signature = ("down {--secret= : A path that grants a bypass cookie} {--retry= : Seconds for the Retry-After header} {--refresh= : Seconds for the Refresh header} "
                 "{--redirect= : Redirect everything to this URL} {--status=503 : The HTTP status} {--render= : A view to render} {--except=* : Paths that stay available}")
    description = "Put the application into maintenance mode"
    boots_services = False

    async def handle(self) -> int:
        import json

        path = Path(self.app.storage_path("framework", "down"))
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in {
            "secret": self.option("secret"), "retry": self.option("retry"), "refresh": self.option("refresh"), "redirect": self.option("redirect"),
            "status": int(self.option("status") or 503), "render": self.option("render"), "except": self.option("except") or [],
        }.items() if v not in (None, [])}
        if data.get("secret") and not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", data["secret"]):
            self.error("The secret may only contain letters, numbers, dashes and underscores (4-64 characters).")
            return 1
        path.write_text(json.dumps(data), encoding="utf-8")
        self.info("Application is now in maintenance mode.")
        if data.get("secret"):
            self.line(f"Bypass: visit /{data['secret']}")
        return 0


class Up(Command):
    signature = "up"
    description = "Bring the application out of maintenance mode"
    boots_services = False

    async def handle(self) -> int:
        path = Path(self.app.storage_path("framework", "down"))
        if not path.exists():
            self.comment("Application is already up.")
            return 0
        path.unlink()
        self.info("Application is now live.")
        return 0
