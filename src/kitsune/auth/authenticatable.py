from __future__ import annotations

from typing import Any


class Authenticatable:
    """Mixin for your User model: ``class User(Authenticatable, Model)``."""

    auth_password_attribute = "password"

    def get_auth_identifier_name(self) -> str:
        return self.get_key_name()  # type: ignore[attr-defined]

    def get_auth_identifier(self) -> Any:
        return self.get_key()  # type: ignore[attr-defined]

    def get_auth_password(self) -> str | None:
        return getattr(self, self.auth_password_attribute, None)

    async def can(self, ability: str, *arguments: Any) -> bool:
        from kitsune.foundation.application import Application

        return await Application.get_instance().make("gate").for_user(self).allows(ability, *arguments)

    async def cannot(self, ability: str, *arguments: Any) -> bool:
        return not await self.can(ability, *arguments)
