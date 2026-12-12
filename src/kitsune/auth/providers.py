"""User providers: how guards find users."""

from __future__ import annotations

import hashlib
from typing import Any

from kitsune.database.coerce import NotCoercible, coerce_for_model
from kitsune.support.helpers import import_string

# A throwaway hash so failed look-ups cost the same as real ones (mitigates user-enumeration timing).
_DUMMY_HASH = None


class ModelUserProvider:
    def __init__(self, app: Any, config: dict[str, Any]) -> None:
        self.app = app
        self.config = config
        self._model: Any = None

    @property
    def model(self) -> Any:
        if self._model is None:
            m = self.config.get("model")
            if m is None:
                raise RuntimeError("No user model configured: set auth.providers.users.model in config/auth.py")
            self._model = import_string(m) if isinstance(m, str) else m
        return self._model

    async def retrieve_by_id(self, identifier: Any) -> Any:
        """Find a user by key. Identifiers arriving from cookies are strings, which PostgreSQL will not compare with an integer."""
        pk = self.model.__primary_key__
        try:
            identifier = coerce_for_model(self.model, pk if isinstance(pk, str) else pk[0], identifier)
        except NotCoercible:
            return None
        return await self.model.find(identifier)

    async def retrieve_by_credentials(self, credentials: dict[str, Any]) -> Any:
        creds = {k: v for k, v in credentials.items() if "password" not in k}
        if not creds:
            return None
        q = self.model.query
        for key, value in creds.items():
            q = q.where_in(key, list(value)) if isinstance(value, (list, tuple)) else q.where(key, value)
        return await q.first()

    async def validate_credentials(self, user: Any, credentials: dict[str, Any]) -> bool:
        global _DUMMY_HASH
        hasher = self.app.make("hash")
        plain = credentials.get("password", "")
        if user is None:
            if _DUMMY_HASH is None:
                _DUMMY_HASH = hasher.make("kitsune-dummy")
            hasher.check(str(plain), _DUMMY_HASH)
            return False
        return hasher.check(str(plain), user.get_auth_password())

    async def retrieve_by_token(self, token_field: str, token: str, hashed: bool = False) -> Any:
        value = hashlib.sha256(token.encode()).hexdigest() if hashed else token
        return await self.model.where(token_field, value).first()
