from kitsune.database import Factory
from kitsune.facades import Hash

from app.models.user import User


class UserFactory(Factory[User]):
    model = User

    def definition(self) -> dict:
        return {
            "name": self.faker.name(),
            "email": self.faker.unique.email(),
            "password": Hash.make("password"),
        }
