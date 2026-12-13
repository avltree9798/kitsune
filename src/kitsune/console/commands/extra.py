"""vendor:publish, storage:link, event:list, db:show, db:table, env and the extra ``make:*`` generators."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from kitsune.console import stubs
from kitsune.console.command import Command
from kitsune.console.commands.make import GeneratorCommand
from kitsune.support.str import Str


def _inside(root: Path, target: Path) -> bool:
    root, target = root.resolve(), target.resolve()
    return target == root or root in target.parents


class VendorPublish(Command):
    signature = "vendor:publish {--tag= : Publish only this tag/group} {--provider= : Publish only this provider class name} {--all : Publish everything} {--force : Overwrite existing files}"
    description = "Publish any publishable assets from vendor packages"
    boots_services = False

    async def handle(self) -> int:
        tag, provider, base = self.option("tag"), self.option("provider"), Path(self.app.base_path())
        entries = [(p, group, files) for p, groups in self.app.publishable.items() for group, files in groups.items()
                   if (not provider or p.__name__ == provider) and (not tag or group == tag)]
        if not entries:
            self.warn("Nothing to publish." if (tag or provider or self.option("all")) else "No publishable assets. Use --tag, --provider or --all.")
            return 0 if not (tag or provider) else 1
        if not (tag or provider or self.option("all")):
            self.table(["Provider", "Tag"], [[p.__name__, group or "(default)"] for p, group, _ in entries])
            return 0
        copied = 0
        for p, group, files in entries:
            for source, destination in files.items():
                target = (base / destination).resolve()
                if not _inside(base, target):
                    self.error(f"Refusing to publish outside the project: {destination}")
                    return 1
                src = Path(source)
                copied += self._copy(src, target)
        self.info(f"Published {copied} file(s).")
        return 0

    def _copy(self, src: Path, target: Path) -> int:
        if src.is_dir():
            return sum(self._copy(child, target / child.name) for child in sorted(src.iterdir()))
        if target.exists() and not self.option("force"):
            self.comment(f"Skipped (exists): {target.relative_to(self.app.base_path())}")
            return 0
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        self.line(f"Copied {target.relative_to(self.app.base_path())}")
        return 1


class StorageLink(Command):
    signature = "storage:link {--force : Replace existing links}"
    description = "Create the symbolic links configured for the application (public/storage -> storage/app/public)"
    boots_services = False

    async def handle(self) -> int:
        base = Path(self.app.base_path())
        links: dict[str, str] = self.app.make("config").get("filesystems.links", {})
        status = 0
        for link, target in links.items():
            link_path, target_path = (base / link), (base / target)
            if not _inside(base, link_path) or not _inside(base, target_path):
                self.error(f"Refusing to link outside the project: {link} -> {target}")
                status = 1
                continue
            if link_path.is_symlink() or link_path.exists():
                if not self.option("force"):
                    self.error(f"The [{link}] link already exists.")
                    status = 1
                    continue
                link_path.unlink() if link_path.is_symlink() else shutil.rmtree(link_path)
            target_path.mkdir(parents=True, exist_ok=True)
            link_path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target_path, link_path, target_is_directory=True)
            self.info(f"The [{link}] link has been connected to [{target}].")
        return status


class EventList(Command):
    signature = "event:list"
    description = "List the application's events and their listeners"
    boots_services = False

    async def handle(self) -> int:
        dispatcher = self.app.make("events")
        rows = []
        for event, listeners in dispatcher._listeners.items():
            name = event if isinstance(event, str) else f"{event.__module__}.{event.__qualname__}"
            for listener in listeners:
                label = f"{listener.__module__}.{listener.__qualname__}" if hasattr(listener, "__qualname__") else repr(listener)
                rows.append([name, label + (" (queued)" if getattr(listener, "should_queue", False) else "")])
        if not rows:
            self.warn("Your application doesn't have any events matching the given criteria.")
            return 0
        self.table(["Event", "Listener"], rows)
        return 0


class DbShow(Command):
    signature = "db:show {--database= : The connection}"
    description = "Display information about the given database"

    async def handle(self) -> int:
        conn = self.app.make("db").connection(self.option("database"))
        tables = sorted(await self.app.make("schema").get_tables())
        self.line(f"Driver:  {type(conn.grammar).__name__.replace('Grammar', '')}")
        self.line(f"Tables:  {len(tables)}\n")
        for t in tables:
            self.line(f"  {t}  ({await self.app.make('db').table(t).count()} rows)")
        return 0


class DbTable(Command):
    signature = "db:table {name : The table}"
    description = "Display information about the given database table"

    async def handle(self) -> int:
        name = self.argument("name")
        if name not in await self.app.make("schema").get_tables():
            self.error(f"Table [{name}] doesn't exist.")
            return 1
        columns = await self.app.make("schema").get_columns(name)
        self.table(["Column", "Type"], [[c.get("name"), c.get("type")] for c in columns])
        return 0


class EnvCommand(Command):
    signature = "env"
    description = "Display the current framework environment"
    boots_services = False

    async def handle(self) -> int:
        self.info(f"The application environment is [{self.app.make('config').get('app.env')}].")
        return 0


# ---- extra generators ---------------------------------------------------------------------------------------------------------------------
class MakeJob(GeneratorCommand):
    signature = "make:job {name : The job class} {--force : Overwrite}"
    description = "Create a new queued job class"
    base_dir, stub, kind = "app/jobs", stubs.JOB, "Job"


class MakeMail(GeneratorCommand):
    signature = "make:mail {name : The mailable class} {--force : Overwrite}"
    description = "Create a new email class"
    base_dir, stub, kind = "app/mail", stubs.MAIL, "Mailable"

    def values(self, cls: str, raw: str) -> dict[str, str]:
        return {"Class": cls, "snake": Str.snake(cls)}


class MakeNotification(GeneratorCommand):
    signature = "make:notification {name : The notification class} {--force : Overwrite}"
    description = "Create a new notification class"
    base_dir, stub, kind = "app/notifications", stubs.NOTIFICATION, "Notification"


class MakeRule(GeneratorCommand):
    signature = "make:rule {name : The validation rule class} {--force : Overwrite}"
    description = "Create a new validation rule"
    base_dir, stub, kind = "app/rules", stubs.RULE, "Rule"


class MakeObserver(GeneratorCommand):
    signature = "make:observer {name : The observer class} {--force : Overwrite}"
    description = "Create a new model observer class"
    base_dir, suffix, stub, kind = "app/observers", "Observer", stubs.OBSERVER, "Observer"


class MakeScope(GeneratorCommand):
    signature = "make:scope {name : The scope class} {--force : Overwrite}"
    description = "Create a new global scope class"
    base_dir, suffix, stub, kind = "app/models/scopes", "Scope", stubs.SCOPE, "Scope"

    def values(self, cls: str, raw: str) -> dict[str, str]:
        return {"Class": cls, "snake": Str.snake(cls).removesuffix("_scope")}


class MakeException(GeneratorCommand):
    signature = "make:exception {name : The exception class} {--force : Overwrite}"
    description = "Create a new custom exception class"
    base_dir, stub, kind = "app/exceptions", stubs.EXCEPTION, "Exception"


class MakeChannel(GeneratorCommand):
    signature = "make:channel {name : The broadcast channel authoriser module} {--force : Overwrite}"
    description = "Create a new broadcast channel authorisation"
    base_dir, stub, kind = "app/broadcasting", stubs.CHANNEL, "Channel"

    def values(self, cls: str, raw: str) -> dict[str, str]:
        return {"Class": cls, "snake": Str.snake(cls).removesuffix("_channel")}


BLADE_VIEW = """@extends('layouts.app')

@section('title', '__TITLE__')

@section('content')
    <h1>__TITLE__</h1>
@endsection
"""


class ViewClear(Command):
    signature = "view:clear"
    description = "Delete the compiled Blade views"

    async def handle(self) -> int:
        removed = self.app.make("view").blade.clear_compiled()
        self.info(f"Compiled views cleared ({removed} removed).")
        return 0


class ViewCache(Command):
    signature = "view:cache"
    description = "Compile every Blade view ahead of time"

    async def handle(self) -> int:
        blade = self.app.make("view").blade
        blade.clear_compiled()
        try:
            count = blade.compile_all()
        except Exception as exc:
            self.error(str(exc))
            return 1
        self.info(f"{count} Blade views cached successfully.")
        return 0


class MakeView(Command):
    signature = "make:view {name : The view, e.g. admin.dashboard} {--blade : Create a Blade view (.blade.html)} {--force : Overwrite}"
    description = "Create a new view"
    boots_services = False

    async def handle(self) -> int:
        import re

        name = self.argument("name")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", name):
            self.error("View names use letters, numbers and underscores, separated by dots.")
            return 1
        views = Path(self.app.resource_path("views"))
        target = views.joinpath(*name.split(".")[:-1], name.split(".")[-1] + (".blade.html" if self.option("blade") else ".html"))
        if target.exists() and not self.option("force"):
            self.error(f"View already exists: {target.relative_to(self.app.base_path())}")
            return 1
        target.parent.mkdir(parents=True, exist_ok=True)
        title = Str.headline(name.split(".")[-1])
        target.write_text(BLADE_VIEW.replace("__TITLE__", title) if self.option("blade") else stubs.render(stubs.VIEW, Class=title))
        self.info(f"View [{target.relative_to(self.app.base_path())}] created successfully.")
        return 0
