from kitsune.database import Migration, SchemaBuilder


class CreateOauthTables(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("oauth_clients", lambda t: (
            t.string("id", 64).unique(), t.string("user_id", 64).nullable(), t.string("name"), t.string("secret", 100).nullable(), t.string("provider").nullable(),
            t.text("redirect"), t.boolean("personal_access_client").default(False), t.boolean("password_client").default(False), t.boolean("revoked").default(False),
            t.timestamps()))
        await schema.create("oauth_auth_codes", lambda t: (
            t.string("id", 100).unique(), t.string("user_id", 64), t.string("client_id", 64), t.text("scopes").nullable(), t.boolean("revoked").default(False),
            t.string("redirect_uri", 500).nullable(), t.string("code_challenge", 128).nullable(), t.string("code_challenge_method", 10).nullable(), t.date_time("expires_at").nullable()))
        await schema.create("oauth_access_tokens", lambda t: (
            t.string("id", 100).unique(), t.string("user_id", 64).nullable(), t.string("client_id", 64), t.string("name").nullable(), t.text("scopes").nullable(),
            t.boolean("revoked").default(False), t.timestamps(), t.date_time("expires_at").nullable()))
        await schema.create("oauth_refresh_tokens", lambda t: (
            t.string("id", 100).unique(), t.string("access_token_id", 100), t.boolean("revoked").default(False), t.date_time("expires_at").nullable()))

    async def down(self, schema: SchemaBuilder) -> None:
        for table in ("oauth_refresh_tokens", "oauth_access_tokens", "oauth_auth_codes", "oauth_clients"):
            await schema.drop_if_exists(table)
