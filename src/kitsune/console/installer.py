"""``kitsune new <name>``: scaffold a new application from the bundled skeleton."""

from __future__ import annotations

import base64
import importlib.util
import re
import secrets
import stat
import sys
from importlib import resources
from pathlib import Path

from kitsune.support.str import Str

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_TEXT_SUFFIXES = {".py", ".md", ".txt", ".html", ".ini", ".example", ".testing", ".gitignore", ""}


def _copy_tree(source, target: Path, replacements: dict[str, str]) -> int:
    count = 0
    target.mkdir(parents=True, exist_ok=True)
    for entry in source.iterdir():
        if entry.name in {"__pycache__"} or entry.name.endswith(".pyc"):
            continue
        dest = target / entry.name
        if entry.is_dir():
            count += _copy_tree(entry, dest, replacements)
            continue
        data = entry.read_bytes()
        if Path(entry.name).suffix in _TEXT_SUFFIXES or entry.name.startswith("."):
            text = data.decode("utf-8")
            for token, value in replacements.items():
                text = text.replace(token, value)
            data = text.encode("utf-8")
        dest.write_bytes(data)
        count += 1
    return count


_WORKER_TOML = """\
# Hoshiko: run this application with `hoshiko dev` and deploy it with `hoshiko deploy`.
name = "{slug}"
entrypoint = "bootstrap.app:app"
interface = "asgi"
python = "3.13"

[databases.DB]
database_id = "{slug}-db"
migrations = "database/hoshiko"

# Durable Objects (one SQLite database per object, one request at a time):
# [durable_objects.COUNTERS]
# class = "app.objects.counter:Counter"
# namespace_id = "counters-v1"
"""

_LOCK = """\
# Hash-locked dependencies for `hoshiko deploy`. Generate it from requirements.txt, for example:
#   uv pip compile requirements.txt --universal --generate-hashes -o requirements.lock
# (`hoshiko dev` runs with the current interpreter and does not need it.)
"""


def _hoshiko_slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")
    return (slug or "app")[:50]


def add_hoshiko(target: Path) -> None:
    """Make a Kitsune application a Hoshiko project: worker.toml, a lock file, the hoshiko connection and SQL migrations."""
    target = Path(target)
    (target / "worker.toml").write_text(_WORKER_TOML.format(slug=_hoshiko_slug(target.name)))
    lock = target / "requirements.lock"
    if not lock.exists():
        lock.write_text(_LOCK)
    env = target / ".env"
    if env.exists():
        text = env.read_text()
        text = re.sub(r"^DB_CONNECTION=.*$", "DB_CONNECTION=hoshiko", text, count=1, flags=re.M)
        env.write_text(text)
    from pyloquent.hoshiko import compile_migrations

    compile_migrations(target / "database" / "migrations", target / "database" / "hoshiko")


def create_project(name: str, parent: Path | None = None, hoshiko: bool = False) -> Path:
    """Create ``<parent>/<name>``. Raises ``ValueError`` for an unsafe name or a non-empty target.

    With ``hoshiko=True`` the application is set up to run on Hoshiko (see :func:`add_hoshiko`).
    """
    if not _NAME.match(name):
        raise ValueError(f'Invalid project name "{name}". Start with a letter; use letters, digits, "-" and "_".')
    target = ((parent or Path.cwd()) / name).resolve()
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"Directory [{target}] already exists and is not empty.")
    if hoshiko and importlib.util.find_spec("pyloquent.hoshiko") is None:
        raise ValueError("--hoshiko needs a Pyloquent release with Hoshiko support (pyloquent.hoshiko); upgrade pyloquent.")

    display = Str.headline(name.replace("-", "_"))
    _copy_tree(resources.files("kitsune") / "skeleton", target, {"__APP_NAME__": display})

    env = target / ".env"
    key = "base64:" + base64.b64encode(secrets.token_bytes(32)).decode()
    env.write_text((target / ".env.example").read_text().replace("APP_KEY=", f"APP_KEY={key}", 1))
    (target / "database").mkdir(exist_ok=True)
    (target / "database" / "database.sqlite").touch()
    for d in ("storage/logs", "storage/framework/sessions", "storage/framework/cache"):
        (target / d).mkdir(parents=True, exist_ok=True)
    shokunin = target / "shokunin"
    shokunin.chmod(shokunin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    if hoshiko:
        add_hoshiko(target)
    return target


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] in (["--version"], ["-V"]):
        from kitsune import __version__

        print(f"Kitsune installer {__version__}")
        return 0
    hoshiko = "--hoshiko" in argv
    argv = [a for a in argv if a != "--hoshiko"]
    if len(argv) != 2 or argv[0] != "new":
        print("Usage: kitsune new <name> [--hoshiko]", file=sys.stderr)
        return 1
    try:
        target = create_project(argv[1], hoshiko=hoshiko)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if hoshiko:
        print(f"\n  Application [{target.name}] created for Hoshiko. 🦊\n\n  cd {target.name}\n  pip install -r requirements.txt\n"
              f"  hoshiko dev\n")
    else:
        print(f"\n  Application [{target.name}] created. 🦊\n\n  cd {target.name}\n  pip install -r requirements.txt\n"
              f"  python shokunin migrate --seed\n  python shokunin serve\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
