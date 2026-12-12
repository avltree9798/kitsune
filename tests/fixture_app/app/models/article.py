from __future__ import annotations

from datetime import datetime
from typing import Optional

from kitsune.database import Model
from kitsune.scout import Searchable


class Article(Searchable, Model):
    __table__ = "articles"
    __fillable__ = ["title", "body", "published", "views", "secret"]
    __hidden__ = ["secret"]

    id: Optional[int] = None
    title: str
    body: str = ""
    published: bool = False
    views: int = 0
    secret: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    def should_be_searchable(self) -> bool:
        return self.title != "unlisted"

    def to_searchable_array(self):
        return {"title": self.title, "body": self.body, "published": self.published, "views": self.views}
