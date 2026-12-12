from __future__ import annotations

from datetime import datetime
from typing import Optional

from kitsune.auth import Authenticatable, MustVerifyEmail
from kitsune.auth.sanctum import HasApiTokens
from kitsune.database import Model
from kitsune.notifications import Notifiable


class User(HasApiTokens, MustVerifyEmail, Notifiable, Authenticatable, Model):
    __table__ = "users"
    __fillable__ = ["name", "email", "password", "api_token"]
    __hidden__ = ["password", "api_token", "remember_token"]

    id: Optional[int] = None
    name: str
    email: str
    password: str = ""
    api_token: Optional[str] = None
    remember_token: Optional[str] = None
    email_verified_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    def posts(self):
        from app.models.post import Post

        return self.has_many(Post, "user_id")
