from kitsune.database import Seeder

from app.models.post import Post


class DatabaseSeeder(Seeder):
    async def run(self) -> None:
        await Post.create({"title": "Seeded post", "published": True})
