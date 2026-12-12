from kitsune.database import Migration, SchemaBuilder


class CreateCacheAndSessionsTables(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("cache", lambda t: (
            t.string("key", 191).unique(),
            t.text("value"),
            t.double("expiration").nullable(),
        ))
        await schema.create("sessions", lambda t: (
            t.string("id", 64).unique(),
            t.text("payload"),
            t.big_integer("last_activity"),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("sessions")
        await schema.drop_if_exists("cache")
