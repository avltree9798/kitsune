"""FormRequest: validation + authorisation encapsulated in a class (injected into controllers)."""

from __future__ import annotations

import inspect
from typing import Any

from kitsune.http.exceptions import AuthorisationException
from kitsune.validation.validator import Validator


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


class FormRequest:
    """Subclass and implement :meth:`rules`. Unknown attributes are delegated to the wrapped request."""

    def __init__(self, request: Any) -> None:
        object.__setattr__(self, "_request", request)
        object.__setattr__(self, "_validated", None)

    def __getattr__(self, name: str) -> Any:
        return getattr(object.__getattribute__(self, "_request"), name)

    # -- override these -----------------------------------------------------------------
    def rules(self) -> dict[str, Any]:
        return {}

    def messages(self) -> dict[str, str]:
        return {}

    def attributes(self) -> dict[str, str]:
        return {}

    def authorise(self) -> Any:
        return True

    def prepare_for_validation(self) -> Any:
        return None

    def with_validator(self, validator: Validator) -> None:
        return None

    # -- machinery ----------------------------------------------------------------------------
    async def resolve(self) -> "FormRequest":
        await _maybe(self.prepare_for_validation())
        if not await _maybe(self.authorise()):
            raise AuthorisationException()
        validator = Validator(self.all(), self.rules(), self.messages(), self.attributes(), app=self.app)
        await _maybe(self.with_validator(validator))
        object.__setattr__(self, "_validated", await validator.validate())
        return self

    def validated(self, key: str | None = None, default: Any = None) -> Any:
        data = object.__getattribute__(self, "_validated")
        if data is None:
            raise RuntimeError("Request has not been validated yet.")
        if key is None:
            return data
        from kitsune.support.helpers import data_get

        return data_get(data, key, default)

    def safe(self) -> dict[str, Any]:
        return self.validated()
