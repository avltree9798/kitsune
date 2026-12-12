async def test_the_application_returns_a_successful_response(client):
    (await client.get("/")).assert_ok().assert_see("Your Kitsune application is running")


async def test_the_health_check_is_up(client):
    (await client.get("/up")).assert_ok()


async def test_the_api_responds(client):
    (await client.get_json("/api/ping")).assert_ok().assert_json({"pong": True})


async def test_translations_are_available(app):
    assert app.make("translator").get("messages.welcome", {"name": "Ann"}) == "Welcome, Ann!"
    assert app.make("translator").choice("messages.items", 3) == "3 items"


async def test_the_user_model_hides_secrets(client):
    from app.models.user import User

    user = await User.create({"name": "Ann", "email": "ann@example.com", "password": "secret"})
    assert "password" not in user.to_dict() and "remember_token" not in user.to_dict()
