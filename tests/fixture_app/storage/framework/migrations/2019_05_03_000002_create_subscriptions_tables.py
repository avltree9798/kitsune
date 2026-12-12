from kitsune.database import Migration, SchemaBuilder


class CreateSubscriptionsTables(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("subscriptions", lambda t: (
            t.id(), t.string("user_id", 64).index(), t.string("type"), t.string("stripe_id").unique(), t.string("stripe_status"), t.string("stripe_price").nullable(),
            t.integer("quantity").nullable(), t.timestamp("trial_ends_at").nullable(), t.timestamp("ends_at").nullable(), t.timestamps()))
        await schema.create("subscription_items", lambda t: (
            t.id(), t.integer("subscription_id").index(), t.string("stripe_id").unique(), t.string("stripe_product"), t.string("stripe_price"), t.integer("quantity").nullable(),
            t.timestamps()))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("subscription_items")
        await schema.drop_if_exists("subscriptions")
