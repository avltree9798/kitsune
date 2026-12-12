from kitsune.auth.passport import HasApiTokens
from app.models.user import User


class PassportUser(HasApiTokens, User):
    __table__ = "users"
