from kitsune.database import Migration, SchemaBuilder


class CreatePostsTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("posts", lambda t: (
            t.id(),
            t.integer("user_id").nullable(),
            t.string("title"),
            t.text("body").nullable(),
            t.boolean("published").default(False),
            t.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("posts")
