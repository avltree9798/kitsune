"""A small ``.env`` parser (the role vlucas/phpdotenv plays in Laravel)."""

from __future__ import annotations

import os
import re
from pathlib import Path

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.*?)\s*$")


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        m = _LINE.match(raw)
        if not m:
            continue
        key, val = m.groups()
        if val[:1] in ("'", '"'):
            quote = val[0]
            end = val.find(quote, 1)
            val = val[1:end] if end != -1 else val[1:]
            if quote == '"':
                val = val.replace("\\n", "\n").replace('\\"', '"')
        else:
            val = re.split(r"\s+#", val, maxsplit=1)[0].strip()
        val = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda mm: values.get(mm.group(1), os.environ.get(mm.group(1), "")), val)
        values[key] = val
    return values


def load(path: str | Path, override: bool = False) -> dict[str, str]:
    """Load a .env file into ``os.environ``. Real environment variables win unless ``override``."""
    path = Path(path)
    if not path.is_file():
        return {}
    values = parse(path.read_text(encoding="utf-8"))
    for key, val in values.items():
        if override or key not in os.environ:
            os.environ[key] = val
    return values
