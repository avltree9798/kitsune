"""The Eloquent-style base model: Pyloquent's Model plus route-model-binding hooks.

Local scopes (``scope_<name>``), ``boot()`` and global scopes are provided natively by
Pyloquent 0.6+, so nothing needs patching here.
"""

from __future__ import annotations

from typing import Any, ClassVar

from pyloquent import Model as PyloquentModel

from kitsune.support.str import Str


class Model(PyloquentModel):
    """Extend this instead of ``pyloquent.Model`` to get implicit route model binding."""

    route_key_name: ClassVar[str | None] = None

    @classmethod
    def get_route_key_name(cls) -> str:
        if cls.route_key_name:
            return cls.route_key_name
        pk = cls.__primary_key__
        return pk if isinstance(pk, str) else pk[0]

    def get_route_key(self) -> Any:
        return getattr(self, self.get_route_key_name())

    @classmethod
    async def resolve_route_binding(cls, value: Any, field: str | None = None) -> Any:
        return await cls.where(field or cls.get_route_key_name(), value).first()

    @classmethod
    def table_name(cls) -> str:
        return cls.__table__ or Str.plural(Str.snake(cls.__name__))
