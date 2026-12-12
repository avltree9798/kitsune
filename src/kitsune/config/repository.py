"""Configuration repository with dot-notation access (Laravel's ``config()``)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from kitsune.support.helpers import data_forget, data_get, data_has, data_set


class Repository:
    def __init__(self, items: dict[str, Any] | None = None) -> None:
        self.items: dict[str, Any] = items or {}

    def has(self, key: str) -> bool:
        return data_has(self.items, key)

    def get(self, key: str | None = None, default: Any = None) -> Any:
        return data_get(self.items, key, default)

    def set(self, key: str | dict[str, Any], value: Any = None) -> None:
        if isinstance(key, dict):
            for k, v in key.items():
                data_set(self.items, k, v)
        else:
            data_set(self.items, key, value)

    def forget(self, key: str) -> None:
        data_forget(self.items, key)

    def push(self, key: str, value: Any) -> None:
        arr = list(self.get(key, []) or [])
        arr.append(value)
        self.set(key, arr)

    def all(self) -> dict[str, Any]:
        return self.items

    def load_directory(self, path: str | Path) -> None:
        """Every ``config/<name>.py`` exposes a ``config`` dict, registered under ``<name>``."""
        path = Path(path)
        if not path.is_dir():
            return
        for file in sorted(path.glob("*.py")):
            if file.name.startswith("_"):
                continue
            spec = importlib.util.spec_from_file_location(f"_kitsune_config_{file.stem}", file)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            cfg = getattr(module, "config", None)
            if isinstance(cfg, dict):
                self.items[file.stem] = cfg

    def __getitem__(self, key: str) -> Any:
        return self.get(key)
