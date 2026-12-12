from kitsune.database import Migration, SchemaBuilder


class CreateJobsTables(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("jobs", lambda t: (
            t.id(),
            t.string("queue", 191).index(),
            t.long_text("payload"),
            t.unsigned_tiny_integer("attempts"),
            t.big_integer("reserved_at").nullable(),
            t.big_integer("available_at"),
            t.big_integer("created_at"),
        ))
        await schema.create("failed_jobs", lambda t: (
            t.id(),
            t.string("uuid", 64).unique(),
            t.text("connection"),
            t.text("queue"),
            t.long_text("payload"),
            t.long_text("exception"),
            t.timestamp("failed_at"),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("failed_jobs")
        await schema.drop_if_exists("jobs")
