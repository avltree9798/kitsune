from kitsune.database import Migration, SchemaBuilder


class CreateTelescopeEntriesTable(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("telescope_entries", lambda t: (
            t.id("sequence"), t.string("uuid", 36).unique(), t.string("batch_id", 36).index(), t.string("family_hash", 64).nullable().index(),
            t.boolean("should_display_on_index").default(True), t.string("type", 30), t.text("content"), t.date_time("created_at").nullable().index()))
        await schema.create("telescope_entries_tags", lambda t: (t.string("entry_uuid", 36).index(), t.string("tag", 191).index()))
        await schema.create("telescope_monitoring", lambda t: (t.string("tag", 191)))

    async def down(self, schema: SchemaBuilder) -> None:
        for table in ("telescope_monitoring", "telescope_entries_tags", "telescope_entries"):
            await schema.drop_if_exists(table)
