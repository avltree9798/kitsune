from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from kitsune.foundation.provider import ServiceProvider

STYLES = ("<style>[wire\\:loading], [wire\\:loading\\.delay], [wire\\:loading\\.inline-block], [wire\\:loading\\.inline], [wire\\:loading\\.block], [wire\\:loading\\.flex], "
          "[wire\\:loading\\.table], [wire\\:loading\\.grid], [wire\\:loading\\.inline-flex] { display: none; } [wire\\:cloak] { display: none !important; }</style>")


class ResolveLivewire:
    """Components that a page's own template placed are mounted after it has rendered (mounting may need the database), and put where their markers are."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def handle(self, request: Any, next: Any, *params: str) -> Any:
        from kitsune.livewire.manager import _PENDING

        _PENDING.set({})
        response = await next(request)
        pending = _PENDING.get()
        if pending and "text/html" in response.headers.get("content-type", "") and hasattr(response, "body"):
            text = await self.app.make("livewire").finish_page(response.body.decode("utf-8"))
            response.body = text.encode("utf-8")
            response.headers["content-length"] = str(len(response.body))
        return response


class LivewireController:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def update(self, request: Any) -> Any:
        from kitsune.http.exceptions import HttpException
        from kitsune.livewire.manager import LivewireError
        from kitsune.livewire.state import StateError

        payload = request.all()
        if not isinstance(payload, dict) or "components" not in payload:
            raise HttpException(422, "A Livewire update must be a JSON object.")
        try:
            return await self.app.make("livewire").update(payload)
        except (LivewireError, StateError) as exc:
            raise HttpException(419 if "tampered" in str(exc) else 422, str(exc)) from None

    async def script(self, request: Any) -> Any:
        from kitsune.http.response import Response

        source = (Path(__file__).parent / "assets" / "livewire.js").read_text(encoding="utf-8")
        return Response(source, 200, {"content-type": "application/javascript; charset=utf-8", "cache-control": "public, max-age=3600"})

    async def upload(self, request: Any) -> Any:
        from kitsune.http.exceptions import HttpException

        files = request.file("files") or []
        files = files if isinstance(files, list) else [files]
        if not files:
            raise HttpException(422, "No file was uploaded.")
        uploads = self.app.make("livewire").uploads
        limit = int(self.app.make("config").get("livewire.upload_max_bytes", 12 * 1024 * 1024))
        references = []
        for file in files:
            content = await file.read()
            if len(content) > limit:
                raise HttpException(413, "The file is too large.")
            references.append(uploads.save(file.filename or "upload", content))
        return {"paths": references}


def _commands() -> list[type]:
    from kitsune.console.command import Command
    from kitsune.console.commands.make import GeneratorCommand
    from kitsune.support.str import Str

    class MakeLivewire(GeneratorCommand):
        signature = "make:livewire {name : The component, e.g. posts.create-post} {--force : Overwrite}"
        description = "Create a Livewire component and its view"
        boots_services = False

        async def handle(self) -> int:
            from pathlib import Path as P

            raw = str(self.argument("name"))
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z][A-Za-z0-9_-]*)*", raw):
                self.error(f'Invalid name "{raw}".')
                return 1
            parts = [Str.snake(p.replace("-", "_")) for p in raw.split(".")]
            cls = Str.studly(parts[-1])
            package = self.app.make("config").get("livewire.namespace", "app.livewire")
            root = P(self.app.base_path(*package.split(".")))
            target = root.joinpath(*parts[:-1], f"{parts[-1]}.py")
            view = P(self.app.resource_path("views", "livewire", *parts[:-1], f"{parts[-1].replace('_', '-')}.blade.html"))
            for path in (target, view):
                if path.exists() and not self.option("force"):
                    self.error(f"File already exists: {path.relative_to(self.app.base_path())}")
                    return 1
            target.parent.mkdir(parents=True, exist_ok=True)
            view.parent.mkdir(parents=True, exist_ok=True)
            base = P(self.app.base_path()).resolve()
            for folder in [f for f in [target.parent, *target.parents] if base in f.resolve().parents]:
                if not (folder / "__init__.py").exists():
                    (folder / "__init__.py").write_text("")
            view_name = "livewire." + ".".join(p.replace("_", "-") for p in parts)
            target.write_text(f"from kitsune.livewire import Component\n\n\nclass {cls}(Component):\n    def render(self):\n        return {view_name!r}\n")
            view.write_text("<div>\n    {{-- Components render exactly one root element. --}}\n</div>\n")
            self.info(f"Component [{target.relative_to(self.app.base_path())}] and view [{view.relative_to(self.app.base_path())}] created successfully.")
            return 0

    class MakeVolt(Command):
        signature = "make:volt {name : The component, e.g. posts.create} {--class : Use the class API instead of functions} {--force : Overwrite}"
        description = "Create a single-file Volt component"
        boots_services = False

        async def handle(self) -> int:
            from pathlib import Path as P

            raw = str(self.argument("name"))
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z][A-Za-z0-9_-]*)*", raw):
                self.error(f'Invalid name "{raw}".')
                return 1
            parts = [p.replace("_", "-").lower() for p in raw.split(".")]
            mount = self.app.make("config").get("volt.mount", ["resources/views/livewire"])[0]
            target = P(self.app.resolve_path(mount)).joinpath(*parts[:-1], f"{parts[-1]}.blade.html")
            if target.exists() and not self.option("force"):
                self.error(f"File already exists: {target}")
                return 1
            target.parent.mkdir(parents=True, exist_ok=True)
            if self.option("class"):
                script = f"class {Str.studly(parts[-1].replace('-', '_'))}(Component):\n    count: int = 0\n\n    def increment(self):\n        self.count += 1\n"
            else:
                script = "state(count=0)\n\ndef increment(this):\n    this.count += 1\n"
            target.write_text(f"@volt\n{script}@endvolt\n\n<div>\n    <button wire:click=\"increment\">{{{{ count }}}}</button>\n</div>\n")
            self.info(f"Volt component [{target}] created successfully.")
            return 0

    return [MakeLivewire, MakeVolt]


class LivewireServiceProvider(ServiceProvider):
    def register(self) -> None:
        from kitsune.livewire.manager import Livewire
        from kitsune.livewire.uploads import Uploads

        config = self.app.make("config")
        for key, default in (("path", "livewire"), ("middleware", ["web"]), ("namespace", "app.livewire"), ("upload_max_bytes", 12 * 1024 * 1024), ("allowed_state_packages", [])):
            if not config.has(f"livewire.{key}"):
                config.set(f"livewire.{key}", default)

        def build(container: Any) -> Livewire:
            manager = Livewire(container)
            manager.uploads = Uploads(container)
            return manager

        self.app.singleton("livewire", build)
        from kitsune.livewire.volt import Volt

        self.app.singleton("volt", lambda c: Volt(c))
        self.app.alias("volt", Volt)
        self.app.alias("livewire", Livewire)
        self.app.make("middleware.registry").append_to_group("web", ResolveLivewire)
        self.commands(_commands())

    def boot(self) -> None:
        config = self.app.make("config")
        prefix = "/" + str(config.get("livewire.path", "livewire")).strip("/")
        router, controller = self.app.make("router"), LivewireController(self.app)
        with router.prefix(prefix).middleware(*list(config.get("livewire.middleware", ["web"]))):
            router.post("/update", controller.update).name("livewire.update")
            router.post("/upload-file", controller.upload).name("livewire.upload")
        router.get(f"{prefix}/livewire.js", controller.script).name("livewire.script")
        blade = self.app.make("view").blade
        blade.directive("livewire", lambda args: f"__out.append(__rt.livewire({args}))")
        blade.directive("livewireStyles", lambda args: f"__out.append(__rt.s({STYLES!r}))")
        blade.directive("livewireScripts", lambda args: "__out.append(__rt.livewire_scripts())")
        blade.directive("livewireScriptConfig", lambda args: "__out.append(__rt.livewire_scripts())")
