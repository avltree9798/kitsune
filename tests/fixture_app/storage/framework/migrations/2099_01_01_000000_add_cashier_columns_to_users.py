# Dated far in the future on purpose: this alters the application's own users table, so it must run after the application's migrations have created it.
from kitsune.database import Migration, SchemaBuilder


class AddCashierColumnsToUsers(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.table("users", lambda t: (
            t.string("stripe_id").nullable().index(), t.string("pm_type").nullable(), t.string("pm_last_four", 4).nullable(), t.timestamp("trial_ends_at").nullable()))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.table("users", lambda t: (t.drop_column("stripe_id"), t.drop_column("pm_type"), t.drop_column("pm_last_four"), t.drop_column("trial_ends_at")))
