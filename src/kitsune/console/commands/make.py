"""``make:*`` generators."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pyloquent.migrations import MigrationCreator

from kitsune.console import stubs
from kitsune.console.command import Command
from kitsune.support.str import Str

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:[/\\.][A-Za-z_][A-Za-z0-9_]*)*$")


class GeneratorCommand(Command):
    boots_services = False
    base_dir = "app"          # relative to the project root
    suffix = ""               # appended to the class name if missing (e.g. "Controller")
    stub = ""

    def resolve(self, raw: str) -> tuple[str, Path]:
        """Validate a user-supplied name and map it to (ClassName, file path). Never leaves ``base_dir``."""
        if not _NAME.match(raw):
            raise ValueError(f'Invalid name "{raw}". Use letters, numbers and underscores (separate sub-folders with "/").')
        parts = re.split(r"[/\\.]", raw)
        cls = Str.studly(parts[-1])
        if self.suffix and not cls.endswith(self.suffix):
            cls += self.suffix
        folders = [Str.snake(p) for p in parts[:-1]]
        path = Path(self.app.base_path(self.base_dir, *folders, f"{Str.snake(cls)}.py")).resolve()
        root = Path(self.app.base_path(self.base_dir)).resolve()
        if root not in path.parents:
            raise ValueError("Refusing to write outside the project.")
        return cls, path

    def values(self, cls: str, raw: str) -> dict[str, str]:
        return {"Class": cls}

    def write(self, path: Path, content: str, kind: str) -> bool:
        if path.exists() and not self.option("force"):
            self.error(f"{kind} already exists: {path.relative_to(self.app.base_path())}")
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        # make every folder up to the base dir a package
        p = path.parent
        base = Path(self.app.base_path())
        while base in p.parents and p != base:
            init = p / "__init__.py"
            if not init.exists():
                init.write_text("")
            p = p.parent
        path.write_text(content)
        self.info(f"{kind} [{path.relative_to(self.app.base_path())}] created successfully.")
        return True

    async def handle(self) -> int:
        try:
            cls, path = self.resolve(self.argument("name"))
        except ValueError as exc:
            self.error(str(exc))
            return 1
        ok = self.write(path, stubs.render(self.stub, **self.values(cls, self.argument("name"))), self.kind)
        return 0 if ok else 1

    kind = "File"


def _module_for(app: Any, path: Path) -> str:
    return ".".join(path.resolve().relative_to(Path(app.base_path()).resolve()).with_suffix("").parts)


class MakeModel(GeneratorCommand):
    signature = "make:model {name : The model class} {--m|migration : Also create a migration} {--c|controller : Also create a controller} {--f|factory : Also create a factory} {--s|seed : Also create a seeder} {--r|resource : Make the controller resourceful} {--a|all : Migration, factory, seeder and controller} {--force : Overwrite}"
    description = "Create a new model class"
    base_dir = "app/models"
    stub = stubs.MODEL
    kind = "Model"

    def values(self, cls: str, raw: str) -> dict[str, str]:
        return {"Class": cls, "table": Str.plural(Str.snake(cls))}

    async def handle(self) -> int:
        code = await super().handle()
        if code:
            return code
        name = self.argument("name").replace("\\", "/").split("/")[-1]
        base = Str.studly(name)
        a = self.option("all")
        if a or self.option("migration"):
            await self.call("make:migration", {"name": f"create_{Str.plural(Str.snake(base))}_table"}, {"create": Str.plural(Str.snake(base))})
        if a or self.option("factory"):
            await self.call("make:factory", {"name": base + "Factory"}, {"model": base, "force": self.option("force")})
        if a or self.option("seed"):
            await self.call("make:seeder", {"name": base + "Seeder"}, {"force": self.option("force")})
        if a or self.option("controller") or self.option("resource"):
            await self.call("make:controller", {"name": base + "Controller"}, {"resource": a or self.option("resource"), "model": base, "force": self.option("force")})
        return 0


class MakeController(GeneratorCommand):
    signature = "make:controller {name : The controller class} {--r|resource : Resource controller} {--api : Resource controller without create/edit} {--i|invokable : Single-action controller} {--model= : Model for route binding} {--force : Overwrite}"
    description = "Create a new controller class"
    base_dir = "app/http/controllers"
    suffix = "Controller"
    kind = "Controller"

    @property
    def stub(self) -> str:  # type: ignore[override]
        if self.option("invokable"):
            return stubs.CONTROLLER_INVOKABLE
        if self.option("api"):
            return stubs.CONTROLLER_API
        if self.option("resource") or self.option("model"):
            return stubs.CONTROLLER_RESOURCE
        return stubs.CONTROLLER_PLAIN

    def values(self, cls: str, raw: str) -> dict[str, str]:
        model = self.option("model")
        if model:
            model = Str.studly(model)
            param = Str.snake(model)
            model_import = f"from app.models.{param} import {model}\n"
            return {
                "Class": cls, "model_import": model_import, "param": param, "param_type": f": {model}",
                "index_body": f"await {model}.all()",
                "store_sig": f"\n    async def store(self, request: Request):\n        return await {model}.create(request.all())\n",
            }
        base = Str.snake(re.sub(r"Controller$", "", cls)) or "item"
        return {
            "Class": cls, "model_import": "", "param": Str.singular(base), "param_type": "",
            "index_body": "[]", "store_sig": "\n    async def store(self, request: Request):\n        return request.all()\n",
        }


class MakeRequest(GeneratorCommand):
    signature = "make:request {name : The form request class} {--force : Overwrite}"
    description = "Create a new form request class"
    base_dir = "app/http/requests"
    suffix = "Request"
    stub = stubs.REQUEST
    kind = "Request"


class MakeMiddleware(GeneratorCommand):
    signature = "make:middleware {name : The middleware class} {--force : Overwrite}"
    description = "Create a new middleware class"
    base_dir = "app/http/middleware"
    stub = stubs.MIDDLEWARE
    kind = "Middleware"


class MakeProvider(GeneratorCommand):
    signature = "make:provider {name : The provider class} {--force : Overwrite}"
    description = "Create a new service provider class"
    base_dir = "app/providers"
    suffix = "ServiceProvider"
    stub = stubs.PROVIDER
    kind = "Provider"


class MakeSeeder(GeneratorCommand):
    signature = "make:seeder {name : The seeder class} {--force : Overwrite}"
    description = "Create a new seeder class"
    base_dir = "database/seeders"
    suffix = "Seeder"
    stub = stubs.SEEDER
    kind = "Seeder"


class MakeFactory(GeneratorCommand):
    signature = "make:factory {name : The factory class} {--model= : The model} {--force : Overwrite}"
    description = "Create a new model factory"
    base_dir = "database/factories"
    suffix = "Factory"
    stub = stubs.FACTORY
    kind = "Factory"

    def values(self, cls: str, raw: str) -> dict[str, str]:
        model = Str.studly(self.option("model") or re.sub(r"Factory$", "", cls))
        return {"Class": cls, "Model": model, "model_import": f"from app.models.{Str.snake(model)} import {model}\n"}


class MakeCommand(GeneratorCommand):
    signature = "make:command {name : The command class} {--command= : The terminal command name} {--force : Overwrite}"
    description = "Create a new console command"
    base_dir = "app/console/commands"
    suffix = "Command"
    stub = stubs.COMMAND
    kind = "Console command"

    def values(self, cls: str, raw: str) -> dict[str, str]:
        default = "app:" + Str.kebab(re.sub(r"Command$", "", cls))
        return {"Class": cls, "command": self.option("command") or default}


class MakePolicy(GeneratorCommand):
    signature = "make:policy {name : The policy class} {--force : Overwrite}"
    description = "Create a new policy class"
    base_dir = "app/policies"
    suffix = "Policy"
    stub = stubs.POLICY
    kind = "Policy"


class MakeResource(GeneratorCommand):
    signature = "make:resource {name : The resource class} {--force : Overwrite}"
    description = "Create a new API resource class"
    base_dir = "app/http/resources"
    suffix = "Resource"
    stub = stubs.RESOURCE
    kind = "Resource"


class MakeEvent(GeneratorCommand):
    signature = "make:event {name : The event class} {--force : Overwrite}"
    description = "Create a new event class"
    base_dir = "app/events"
    stub = stubs.EVENT
    kind = "Event"


class MakeListener(GeneratorCommand):
    signature = "make:listener {name : The listener class} {--force : Overwrite}"
    description = "Create a new event listener class"
    base_dir = "app/listeners"
    stub = stubs.LISTENER
    kind = "Listener"


class MakeTest(GeneratorCommand):
    signature = "make:test {name : The test name} {--force : Overwrite}"
    description = "Create a new test file"
    base_dir = "tests"
    stub = stubs.TEST
    kind = "Test"

    def resolve(self, raw: str) -> tuple[str, Path]:
        cls, path = super().resolve(raw)
        path = path.with_name("test_" + path.name.removeprefix("test_"))
        return cls, path

    def values(self, cls: str, raw: str) -> dict[str, str]:
        return {"Class": cls, "snake": Str.snake(cls).removeprefix("test_")}


def resolve_model(path: str) -> Any:
    """Import a model from ``app.models.post.Post``, ``app.models.post:Post`` or just ``Post`` (-> ``app.models.post.Post``)."""
    from kitsune.support.helpers import import_string

    if "." not in path and ":" not in path:
        path = f"app.models.{Str.snake(path)}.{Str.studly(path)}"
    return import_string(path)


class MakeMigration(Command):
    signature = (
        "make:migration {name : The migration name, e.g. create_posts_table} {--create= : The table to be created} "
        "{--table= : The table to migrate} {--model= : Build a create-table migration from a model's fields (Post or app.models.post.Post)}"
    )
    description = "Create a new migration file"
    boots_services = False

    async def handle(self) -> int:
        name = self.argument("name")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            self.error("Migration names may only contain letters, numbers and underscores.")
            return 1
        name = Str.snake(name)
        directory = Path(self.app.base_path(self.app.make("config").get("database.migrations", "database/migrations")))
        if any(directory.glob(f"*_{name}.py")):
            self.error(f"A [{name}] migration already exists.")
            return 1
        creator = MigrationCreator(str(directory))

        if self.option("model"):
            from pyloquent.migrations.generator import generate_create_migration

            try:
                model = resolve_model(self.option("model"))
            except (ImportError, AttributeError, ValueError) as exc:
                self.error(f"Cannot load model [{self.option('model')}]: {exc}")
                return 1
            file = await creator.create_from_content(name, generate_create_migration(model, name))
        else:
            create, table = self.option("create"), self.option("table")
            if not create and not table:
                m = re.fullmatch(r"create_(\w+?)_table", name)
                if m:
                    create = m.group(1)
                else:
                    m = re.fullmatch(r"(?:add|alter|update|remove|drop)_\w+?_(?:to|from|in)_(\w+?)(?:_table)?", name)
                    if m:
                        table = m.group(1)
            for t in (create, table):
                if t and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t):
                    self.error("Invalid table name.")
                    return 1
            # File naming and stubs come from Pyloquent's MigrationCreator.
            file = await creator.create(name, table=create or table, create=bool(create))
        self.info(f"Migration [{Path(file).relative_to(self.app.base_path())}] created successfully.")
        return 0


class MigrateDiff(Command):
    signature = "migrate:diff {name : The migration name, e.g. add_color_to_widgets} {--model= : The model to compare with its table}"
    description = "Generate an alter migration by comparing a model with the live database table"

    async def handle(self) -> int:
        from pyloquent.migrations.generator import generate_diff_migration, get_table_name

        if not self.option("model"):
            self.error("The --model option is required.")
            return 1
        name = self.argument("name")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            self.error("Migration names may only contain letters, numbers and underscores.")
            return 1
        try:
            model = resolve_model(self.option("model"))
        except (ImportError, AttributeError, ValueError) as exc:
            self.error(f"Cannot load model [{self.option('model')}]: {exc}")
            return 1
        table = get_table_name(model)
        existing = [row["name"] for row in await self.app.make("schema").get_columns(table)]
        if not existing:
            self.warn(f"Table [{table}] does not exist yet; use make:migration --model to create it.")
            return 1
        directory = Path(self.app.base_path(self.app.make("config").get("database.migrations", "database/migrations")))
        if any(directory.glob(f"*_{Str.snake(name)}.py")):
            self.error(f"A [{Str.snake(name)}] migration already exists.")
            return 1
        file = await MigrationCreator(str(directory)).create_from_content(Str.snake(name), generate_diff_migration(model, existing, Str.snake(name)))
        self.info(f"Migration [{Path(file).relative_to(self.app.base_path())}] created successfully.")
        return 0
