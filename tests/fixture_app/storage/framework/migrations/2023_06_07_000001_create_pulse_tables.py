from kitsune.database import Migration, SchemaBuilder


class CreatePulseTables(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("pulse_values", lambda t: (
            t.id(), t.integer("timestamp").index(), t.string("type").index(), t.text("entry_key"), t.string("key_hash", 32), t.text("value"), t.unique(["type", "key_hash"])))
        await schema.create("pulse_entries", lambda t: (
            t.id(), t.integer("timestamp").index(), t.string("type").index(), t.text("entry_key"), t.string("key_hash", 32).index(), t.big_integer("value").nullable()))
        await schema.create("pulse_aggregates", lambda t: (
            t.id(), t.integer("bucket"), t.integer("period"), t.string("type"), t.text("entry_key"), t.string("key_hash", 32), t.string("aggregate", 16), t.double("value"),
            t.integer("count").nullable(), t.unique(["bucket", "period", "type", "aggregate", "key_hash"]), t.index(["period", "bucket"]), t.index("type"),
            t.index(["period", "type", "aggregate", "bucket"])))

    async def down(self, schema: SchemaBuilder) -> None:
        for table in ("pulse_aggregates", "pulse_entries", "pulse_values"):
            await schema.drop_if_exists(table)
