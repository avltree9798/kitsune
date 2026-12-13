from kitsune.database import Migration, SchemaBuilder


class CreatePersonalAccessTokensTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("personal_access_tokens", lambda t: (
            t.id(),
            t.string("tokenable_type"),
            t.string("tokenable_id", 64),
            t.string("name"),
            t.string("token", 64).unique(),
            t.text("abilities").nullable(),
            t.timestamp("last_used_at").nullable(),
            t.date_time("expires_at").nullable(),
            t.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("personal_access_tokens")
