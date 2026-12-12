from kitsune.database import Migration, SchemaBuilder


class CreateUsersTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("users", lambda t: (
            t.id(),
            t.string("name"),
            t.string("email").unique(),
            t.string("password"),
            t.string("api_token").nullable().unique(),
            t.string("remember_token", 100).nullable(),
            t.timestamp("email_verified_at").nullable(),
            t.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("users")
