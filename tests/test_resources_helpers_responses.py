"""API resources, global helpers, response safety, MessageBag, guards and the global CLI entry point."""
import os
import subprocess
import sys

import pytest

from app.models.post import Post
from app.models.user import User
from kitsune import helpers
from kitsune.facades import Auth, Route
from kitsune.http.resources import JsonResource
from kitsune.http.response import JsonResponse, Redirect, response
from kitsune.validation import MessageBag


class PostResource(JsonResource):
    def to_dict(self, request):
        p = self.resource
        return {
            "id": p.id,
            "title": p.title,
            "draft": self.when(not p.published, True),
            "extra": self.merge_when(p.published, {"visible": "yes"}),
        }


async def test_json_resource_wraps_data_and_drops_conditional_attributes(app, client):
    @Route.get("/r/{post}")
    async def one(post: Post):
        return PostResource(post).additional({"meta": {"v": 1}})

    pub = await Post.create({"title": "Live", "published": True})
    draft = await Post.create({"title": "WIP", "published": False})
    r = await client.get_json(f"/r/{pub.id}")
    r.assert_exact_json({"data": {"id": pub.id, "title": "Live", "visible": "yes"}, "meta": {"v": 1}})
    (await client.get_json(f"/r/{draft.id}")).assert_exact_json({"data": {"id": draft.id, "title": "WIP", "draft": True}, "meta": {"v": 1}})


async def test_resource_collections_including_paginator_results(app, client):
    for t in "abc":
        await Post.create({"title": t, "published": True})

    @Route.get("/rc")
    async def many():
        return PostResource.collection(await Post.query.order_by("id").get())

    @Route.get("/rp")
    async def paged():
        return PostResource.collection(await Post.query.order_by("id").paginate(per_page=2, page=2))

    assert [d["title"] for d in (await client.get_json("/rc")).json("data")] == ["a", "b", "c"]
    page = await client.get_json("/rp")
    assert [d["title"] for d in page.json("data")] == ["c"]
    assert page.json("meta.total") == 3 and page.json("meta.current_page") == 2 and page.json("meta.last_page") == 2


def test_message_bag_behaviour():
    bag = MessageBag({"email": ["bad"], "name": "req"})
    bag.add("email", "bad").add("email", "worse")
    assert bag.get("email") == ["bad", "worse"] and bag.first("email") == "bad" and bag.first("zz", "-") == "-"
    assert bag.has("email") and bag.has(["email", "name"]) and not bag.has("zz") and bag.has_any(["zz", "name"])
    assert bag.count() == 3 and len(bag) == 3 and "email" in bag and bag.keys() == ["email", "name"]
    assert MessageBag().is_empty() and bag.is_not_empty() and bool(MessageBag()) is True
    wild = MessageBag({"items.0.n": ["a"], "items.1.n": ["b"]})
    assert wild.get("items.*.n") == ["a", "b"] and wild.has("items.*.n")
    assert bag.merge({"x": ["y"]}).first("x") == "y" and bag.to_dict()["name"] == ["req"]


def test_redirects_cannot_inject_headers_and_json_encodes_rich_types():
    evil = Redirect("/ok\r\nSet-Cookie: pwned=1")
    assert "\r" not in evil.headers["location"] and "\n" not in evil.headers["location"]
    assert "pwned" not in {k.lower() for k in evil.headers.keys()}
    # user-influenced URLs (e.g. back() from the Referer header) are percent-encoded, so CR/LF can never reach a header
    assert evil.headers["location"] == "/ok%0D%0ASet-Cookie:%20pwned=1"
    r = JsonResponse({"d": __import__("datetime").datetime(2024, 1, 2, 3, 4, 5), "s": {1, 2}})
    assert b'"2024-01-02T03:04:05"' in r.body


def test_response_factory_shapes():
    assert response.json({"a": 1}).status_code == 200 and response.no_content().status_code == 204
    assert response.make({"a": 1}).media_type == "application/json" and response.make("<p>x</p>").media_type == "text/html"
    assert response.text("t").body == b"t" and response.make(b"raw").body == b"raw"
    assert response.redirect_to("/x", 301).status_code == 301


async def test_global_helpers(app, client):
    assert helpers.config("app.name") == "Fixture" and helpers.config("nope.x", "d") == "d"
    helpers.config({"custom.key": 5})
    assert helpers.config("custom.key") == 5
    assert helpers.route("user.posts", {"user": 3}) == "/users/3/posts" and helpers.url("/a") == "http://localhost:8000/a"
    assert helpers.asset("css/app.css") == "/css/app.css"
    assert helpers.app("config") is app.make("config") and helpers.base_path("x").endswith("fixture_app/x")
    assert helpers.bcrypt("pw", n=16).startswith("$scrypt$") and helpers.collect([1, 2]).to_array() == [1, 2]
    assert helpers.session("k", "dflt") == "dflt" and helpers.request() is None and helpers.csrf_token() == ""
    assert helpers.blank("  ") and helpers.filled("a") and helpers.value(lambda: 3) == 3 and helpers.tap([1], lambda x: x.append(2)) == [1, 2]
    helpers.logger("hello")
    with pytest.raises(Exception):
        helpers.abort(404)
    assert (await helpers.event("unlistened")) == []


async def test_guards_acting_as_logout_and_custom_request_guard(app, client):
    user = await User.create({"name": "G", "email": "g@example.com", "password": "x", "api_token": "tok-g"})
    client.acting_as(user)
    Route.get("/who", lambda request: request.user()).middleware("auth")
    (await client.get_json("/who")).assert_ok().assert_json({"email": "g@example.com"})
    client.acting_as(user, "api")
    Route.get("/who-api", lambda request: request.user("api")).middleware("auth:api")
    (await client.get_json("/who-api")).assert_ok()
    app.make("auth").via_request("header-guard", lambda request: user if request.headers.get("x-key") == "k" else None)
    app.make("config").set("auth.guards.hdr", {"driver": "header-guard", "provider": "users"})
    Route.get("/hdr", lambda: {"ok": True}).middleware("auth:hdr")
    (await client.get_json("/hdr", headers={"x-key": "k"})).assert_ok()
    (await client.get_json("/hdr")).assert_unauthorised()
    assert await app.make("auth").guard("api").validate({"email": "g@example.com", "password": "x"}) is False
    with pytest.raises(KeyError):
        app.make("auth").guard("missing")


def test_global_cli_finds_the_project_and_reports_a_missing_one(tmp_path):
    from kitsune.console.cli import find_project

    here = os.path.join(os.path.dirname(__file__), "fixture_app")
    assert find_project(__import__("pathlib").Path(here) / "app" / "models").name == "fixture_app"
    assert find_project(tmp_path) is None
    proc = subprocess.run([sys.executable, "-m", "kitsune.console.cli", "list"], cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 1 and "no application found" in proc.stderr
    ok = subprocess.run([sys.executable, "-m", "kitsune.console.cli", "inspire"], cwd=here, capture_output=True, text=True, env={**os.environ, "PYTHONPATH": here})
    assert ok.returncode == 0 and ok.stdout.strip(), ok.stderr
