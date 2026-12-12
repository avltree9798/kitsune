"""Phase 1: routing, DI, errors and responses through the real application."""


async def test_health_route_is_up(client):
    (await client.get("/up")).assert_ok().assert_see("Application up")


async def test_closure_route_renders_a_view(client):
    r = await client.get("/")
    r.assert_ok().assert_see("Hello Kitsune")
    r.assert_see("&lt;b&gt;")   # {{ }} escapes HTML


async def test_api_route_returns_json(client):
    r = await client.get_json("/api/ping")
    r.assert_ok().assert_json({"pong": True})


async def test_unknown_route_is_404_json_and_html(client):
    (await client.get_json("/nope")).assert_not_found().assert_json({"message": "Not Found"})
    (await client.get("/nope")).assert_not_found().assert_see("404")


async def test_wrong_method_is_405_with_allow_header(client):
    r = await client.post_json("/api/ping")
    r.assert_status(405)
    assert "GET" in r.headers["allow"]


async def test_route_constraints_and_optional_parameters(client):
    (await client.get_json("/users/5/posts")).assert_json({"user": "5", "post": None})
    (await client.get_json("/users/5/posts/9")).assert_json({"user": "5", "post": "9"})
    (await client.get_json("/users/abc/posts")).assert_not_found()
