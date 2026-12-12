"""The ``notifications`` table's model (``shokunin notifications:table``)."""

from __future__ import annotations

import datetime as _dt
from typing import Any, ClassVar, Optional

from kitsune.database import Model


class DatabaseNotification(Model):
    __table__ = "notifications"
    __primary_key__ = "id"
    __incrementing__ = False
    __key_type__ = "str"
    __fillable__ = ["id", "type", "notifiable_type", "notifiable_id", "data", "read_at"]
    __casts__: ClassVar[dict[str, str]] = {"data": "json"}

    id: Optional[str] = None
    type: str
    notifiable_type: str
    notifiable_id: str
    data: Any = None
    read_at: Optional[_dt.datetime] = None
    created_at: Optional[_dt.datetime] = None
    updated_at: Optional[_dt.datetime] = None

    @property
    def is_read(self) -> bool:
        return self.read_at is not None

    @property
    def is_unread(self) -> bool:
        return self.read_at is None

    async def mark_as_read(self) -> "DatabaseNotification":
        if self.read_at is None:
            self.read_at = _dt.datetime.now().replace(microsecond=0)
            await self.save()
        return self

    async def mark_as_unread(self) -> "DatabaseNotification":
        if self.read_at is not None:
            self.read_at = None
            await self.save()
        return self

    @classmethod
    def scope_unread(cls, query: Any) -> Any:
        return query.where_null("read_at")

    @classmethod
    def scope_read(cls, query: Any) -> Any:
        return query.where_not_null("read_at")
