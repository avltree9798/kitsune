async def test_the_application_returns_a_successful_response(client):
    (await client.get("/")).assert_ok().assert_see("Your Kitsune application is running")


async def test_the_health_check_is_up(client):
    (await client.get("/up")).assert_ok()


async def test_the_api_responds(client):
    (await client.get_json("/api/ping")).assert_ok().assert_json({"pong": True})
