from kitsune.database import Migration, SchemaBuilder


class CreateFeaturesTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("features", lambda t: (
            t.id(), t.string("name"), t.string("scope"), t.text("value"), t.timestamps(), t.unique(["name", "scope"])))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("features")
