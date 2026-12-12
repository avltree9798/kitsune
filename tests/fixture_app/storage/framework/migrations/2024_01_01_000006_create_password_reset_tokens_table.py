from kitsune.database import Migration, SchemaBuilder


class CreatePasswordResetTokensTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("password_reset_tokens", lambda t: (
            t.string("email", 191).unique(),
            t.string("token"),
            t.timestamp("created_at").nullable(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("password_reset_tokens")
