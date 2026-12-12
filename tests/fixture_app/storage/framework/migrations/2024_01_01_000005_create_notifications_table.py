from kitsune.database import Migration, SchemaBuilder


class CreateNotificationsTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("notifications", lambda t: (
            t.string("id", 64).unique(),
            t.string("type"),
            t.string("notifiable_type"),
            t.string("notifiable_id", 64),
            t.text("data"),
            t.timestamp("read_at").nullable(),
            t.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("notifications")
