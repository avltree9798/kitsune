from kitsune.database import Migration


class CreateBlogThingsTable(Migration):
    async def up(self, schema):
        await schema.create('blog_things', lambda t: (t.id(), t.string('name')))

    async def down(self, schema):
        await schema.drop_if_exists('blog_things')
