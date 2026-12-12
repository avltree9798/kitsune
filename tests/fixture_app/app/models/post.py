from __future__ import annotations

from datetime import datetime
from typing import Optional

from kitsune.database import Model


class Post(Model):
    __table__ = "posts"
    __fillable__ = ["user_id", "title", "body", "published"]

    id: Optional[int] = None
    user_id: Optional[int] = None
    title: str
    body: str = ""
    published: bool = False
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    @classmethod
    def scope_published(cls, query):
        return query.where("published", True)

    @classmethod
    def scope_titled(cls, query, title):
        return query.where("title", title)
