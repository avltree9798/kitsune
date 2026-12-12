"""Kitsune (狐) — a Laravel-inspired web framework for Python, powered by Pyloquent."""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.1.0"

# Lazily resolved to keep ``import kitsune`` cheap and free of import cycles.
_EXPORTS = {
    "Application": "kitsune.foundation",
    "ServiceProvider": "kitsune.foundation",
    "Controller": "kitsune.http",
    "Request": "kitsune.http",
    "Response": "kitsune.http",
    "JsonResponse": "kitsune.http",
    "Redirect": "kitsune.http",
    "HttpException": "kitsune.http",
    "abort": "kitsune.http",
    "redirect": "kitsune.http",
    "back": "kitsune.http",
    "response": "kitsune.http",
    "Model": "kitsune.database",
    "Migration": "kitsune.database",
    "Seeder": "kitsune.database",
    "Factory": "kitsune.database",
    "FormRequest": "kitsune.validation",
    "Validator": "kitsune.validation",
    "Rule": "kitsune.validation",
    "Password": "kitsune.validation",
    "ValidationException": "kitsune.validation",
    "Authenticatable": "kitsune.auth",
    "Command": "kitsune.console",
    "Str": "kitsune.support",
    "env": "kitsune.support",
}

__all__ = ["__version__", *_EXPORTS]


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        return getattr(importlib.import_module(_EXPORTS[name]), name)
    raise AttributeError(f"module 'kitsune' has no attribute {name!r}")
