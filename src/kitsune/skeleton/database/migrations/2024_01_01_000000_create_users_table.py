from kitsune.database import Migration, SchemaBuilder


class CreateUsersTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("users", lambda table: (
            table.id(),
            table.string("name"),
            table.string("email").unique(),
            table.string("password"),
            table.string("api_token").nullable().unique(),
                table.string("remember_token", 100).nullable(),
                table.timestamp("email_verified_at").nullable(),
            table.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("users")
