"""Developer tooling commands: ``pint`` (code style), ``sail:install`` (Docker development environment), ``homestead:make`` (a Vagrant box) and ``envoy:*`` live in their own modules."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from kitsune.console.command import Command

PRESETS: dict[str, dict[str, Any]] = {
    "kitsune": {"select": ["E4", "E7", "E9", "F", "I", "UP"], "ignore": ["E501", "UP007"], "line_length": 180},
    "strict": {"select": ["E", "W", "F", "I", "UP", "B", "C4", "SIM", "RUF"], "ignore": ["E501", "UP007", "B008", "SIM108"], "line_length": 120},
    "minimal": {"select": ["F401"], "ignore": [], "line_length": 180},
}
DEFAULT_PATHS = ["app", "bootstrap", "config", "database", "routes", "tests"]


def ruff_config(settings: dict[str, Any]) -> str:
    """The Ruff configuration (TOML) for a ``pint.json`` and a preset."""
    preset = PRESETS[settings["preset"]]
    select = settings.get("rules", {}).get("select", preset["select"])
    ignore = settings.get("rules", {}).get("ignore", preset["ignore"])
    exclude = [*settings.get("exclude", []), "**/storage/**", "**/__pycache__/**", "**/node_modules/**"]
    quote = settings.get("quote_style", "double")
    return "\n".join([
        f"line-length = {int(settings.get('line_length', preset['line_length']))}",
        'target-version = "py310"',
        f"exclude = {json.dumps(exclude)}",
        "",
        "[lint]",
        f"select = {json.dumps(select)}",
        f"ignore = {json.dumps(ignore)}",
        "",
        "[format]",
        f"quote-style = {json.dumps(quote)}",
        'indent-style = "space"',
        "",
    ])


class Pint(Command):
    signature = ("pint {paths?* : Files or directories (default: app, bootstrap, config, database, routes, tests)} {--test : Report problems without changing any file} "
                 "{--dirty : Only the files git says have changed} {--preset= : kitsune, strict or minimal} {--config= : A pint.json to use}")
    description = "Fix code style (Ruff, with a Laravel-Pint-like preset)"
    boots_services = False

    def settings(self) -> dict[str, Any]:
        config = Path(self.app.base_path(self.option("config") or "pint.json"))
        settings: dict[str, Any] = json.loads(config.read_text()) if config.is_file() else {}
        settings["preset"] = self.option("preset") or settings.get("preset", "kitsune")
        if settings["preset"] not in PRESETS:
            raise ValueError(f"Unknown preset [{settings['preset']}]; use one of: {', '.join(PRESETS)}.")
        return settings

    def targets(self) -> list[str]:
        root = Path(self.app.base_path())
        requested = list(self.argument("paths") or []) or [p for p in DEFAULT_PATHS if (root / p).exists()]
        if not self.option("dirty"):
            return requested
        listing = subprocess.run(["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True)
        changed = []
        for line in listing.stdout.splitlines():
            path = line[3:].split(" -> ")[-1].strip().strip('"')
            if path.endswith(".py") and (root / path).is_file() and any(path == r or path.startswith(r.rstrip("/") + "/") for r in requested):
                changed.append(path)
        return changed

    def ruff(self, config: str, *arguments: str) -> int:
        return subprocess.call([sys.executable, "-m", "ruff", *arguments, "--config", config], cwd=self.app.base_path())

    async def handle(self) -> int:
        try:
            settings = self.settings()
        except (ValueError, json.JSONDecodeError) as exc:
            self.error(str(exc))
            return 1
        if subprocess.run([sys.executable, "-m", "ruff", "--version"], capture_output=True).returncode != 0:
            self.error("Ruff is not installed: pip install 'kitsune-framework[pint]'")
            return 1
        targets = self.targets()
        if not targets:
            self.info("Nothing to check.")
            return 0
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "ruff.toml"
            config.write_text(ruff_config(settings))
            if self.option("test"):
                lint = self.ruff(str(config), "check", *targets)
                style = self.ruff(str(config), "format", "--check", *targets)
                status = 0 if lint == 0 and style == 0 else 1
            else:
                self.ruff(str(config), "check", "--fix", "--quiet", *targets)
                self.ruff(str(config), "format", "--quiet", *targets)
                status = self.ruff(str(config), "check", "--quiet", *targets)
        self.info("Style is clean." if status == 0 else "Some problems remain.")
        return status
