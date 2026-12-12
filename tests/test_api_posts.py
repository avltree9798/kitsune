"""Phase 1-4 in one flow: API resource, form request validation, model binding, policies, token auth."""
import pytest

from app.models.post import Post
from app.models.user import User


@pytest.fixture
async def alice(app):
    return await User.create({"name": "Alice", "email": "alice@example.com", "password": app.make("hash").make("secret-pw"), "api_token": "tok-alice"})


@pytest.fixture
async def bob(app):
    return await User.create({"name": "Bob", "email": "bob@example.com", "password": "x", "api_token": "tok-bob"})


async def test_index_lists_only_published_posts_via_a_local_scope(client, alice):
    await Post.create({"user_id": alice.id, "title": "Public", "published": True})
    await Post.create({"user_id": alice.id, "title": "Draft", "published": False})
    r = await client.get_json("/api/posts")
    r.assert_ok().assert_json_count(1)
    assert r.json()[0]["title"] == "Public"


async def test_store_requires_authentication(client):
    (await client.post_json("/api/posts", {"title": "Hello"})).assert_unauthorised()


async def test_store_validates_input_with_a_form_request(client, alice):
    client.with_token("tok-alice")
    r = await client.post_json("/api/posts", {"title": "x"})
    r.assert_json_validation_errors("title")
    assert r.json("errors.title.0") == "The title field must be at least 3 characters."
    assert "message" in r.json()


async def test_store_creates_a_post_for_the_token_user(client, alice):
    client.with_token("tok-alice")
    r = await client.post_json("/api/posts", {"title": "Hello world", "body": "b", "published": True})
    r.assert_created().assert_json({"title": "Hello world", "user_id": alice.id})
    assert await Post.where("title", "Hello world").count() == 1


async def test_show_uses_implicit_model_binding_and_404s_for_missing(client, alice):
    post = await Post.create({"user_id": alice.id, "title": "Bound", "published": True})
    (await client.get_json(f"/api/posts/{post.id}")).assert_ok().assert_json({"id": post.id, "title": "Bound"})
    (await client.get_json("/api/posts/9999")).assert_not_found()


async def test_policy_blocks_other_users_and_allows_the_owner(client, alice, bob):
    post = await Post.create({"user_id": alice.id, "title": "Mine", "published": True})
    client.with_token("tok-bob")
    (await client.put_json(f"/api/posts/{post.id}", {"title": "Hijack"})).assert_forbidden()
    (await client.delete_json(f"/api/posts/{post.id}")).assert_forbidden()
    client.with_token("tok-alice")
    (await client.put_json(f"/api/posts/{post.id}", {"title": "Edited"})).assert_ok().assert_json({"title": "Edited"})
    (await client.delete_json(f"/api/posts/{post.id}")).assert_no_content()
    assert await Post.find(post.id) is None


async def test_me_endpoint_hides_sensitive_attributes(client, alice):
    client.with_token("tok-alice")
    r = await client.get_json("/api/me")
    r.assert_ok().assert_json({"email": "alice@example.com"})
    assert "password" not in r.json() and "api_token" not in r.json()
