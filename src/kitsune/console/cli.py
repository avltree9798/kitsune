"""``shokunin`` — finds the project (a directory containing bootstrap/app.py) and runs its console kernel."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path


def find_project(start: Path | None = None) -> Path | None:
    cur = (start or Path.cwd()).resolve()
    for d in [cur, *cur.parents]:
        if (d / "bootstrap" / "app.py").is_file():
            return d
    return None


def load_app(project: Path):
    sys.path.insert(0, str(project))
    os.chdir(project)
    spec = importlib.util.spec_from_file_location("bootstrap_app", project / "bootstrap" / "app.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


def main(argv: list[str] | None = None) -> int:
    project = find_project()
    if project is None:
        print("Kitsune: no application found here (looked for bootstrap/app.py). Create one with `kitsune new <name>`.", file=sys.stderr)
        return 1
    app = load_app(project)
    return app.make("console").main(argv)


if __name__ == "__main__":
    sys.exit(main())
