from kitsune.database import Migration, SchemaBuilder


class CreateArticlesTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("articles", lambda t: (
            t.id(), t.string("title"), t.text("body").nullable(), t.boolean("published").default(False), t.integer("views").default(0), t.string("secret").nullable(), t.timestamps()))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("articles")
