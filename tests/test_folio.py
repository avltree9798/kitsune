"""Folio: URLs from files, parameters, model binding, catch-alls, middleware, names and the list command."""
import io

import pytest

from kitsune.console.command import Output
from kitsune.folio import FolioError
from app.models.post import Post
from test_blade import views  # noqa: F401


@pytest.fixture
def folio(app, views, client, tmp_path):
    root = tmp_path / "views"
    folio = app.make("folio")
    folio.mounts.clear()

    def build(pages: dict[str, str], **options):
        for name, source in pages.items():
            target = root / "pages" / (name + ".blade.html")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        folio.route(str(root / "pages"), **options)
        return folio.register()

    return build


async def test_files_become_urls(folio, client):
    pages = folio({"index": "home", "about": "about us", "users/index": "all users", "users/create": "new user", "users/[id]": "user {{ id }}", "docs/[...path]": "docs: {{ path }}",
                   "_partial": "never a page", "blog/_draft": "hidden", "blog/index": "blog"}, uri="/s")
    uris = [p.uri for p in pages]
    assert uris.index("/s/users/create") < uris.index("/s/users/{id}") and uris.index("/s/docs/{path}") > uris.index("/s/about") and "/s/_partial" not in uris and "/s/blog/_draft" not in uris
    for url, expected in (("/s", "home"), ("/s/about", "about us"), ("/s/users", "all users"), ("/s/users/create", "new user"), ("/s/users/42", "user 42"), ("/s/docs/a/b/c", "docs: a/b/c"),
                          ("/s/blog", "blog")):
        assert (await client.get(url)).text == expected, url
    (await client.get("/s/nothing-here")).assert_not_found()
    (await client.get("/s/_partial")).assert_not_found()
    (await client.post_json("/s/about", {})).assert_status(405)


async def test_model_binding(folio, client):
    post = await Post.create({"title": "Hello"})
    folio({"posts/[Post]": "#{{ post.id }}: {{ post.title }}", "titled/[Post:title]": "by title: {{ post.id }}"}, uri="/m")
    assert (await client.get(f"/m/posts/{post.id}")).text == f"#{post.id}: Hello"
    (await client.get("/m/posts/9999")).assert_not_found()
    assert (await client.get("/m/titled/Hello")).text == f"by title: {post.id}"
    (await client.get("/m/titled/Nope")).assert_not_found()


async def test_middleware_names_and_prefixes(folio, client, app):
    from kitsune.facades import Route

    pages = folio({"secret": "@middleware('auth', 'verified')@name('secret.page')hidden", "admin/panel": "panel", "open": "open"}, uri="/site", middleware={"admin/*": ["auth"]})
    by_uri = {p.uri: p for p in pages}
    assert by_uri["/site/secret"].middleware == ["auth", "verified"] and by_uri["/site/secret"].name == "secret.page" and by_uri["/site/admin/panel"].middleware == ["auth"]
    assert by_uri["/site/open"].middleware == [] and app.make("router").url("secret.page") == "/site/secret"
    (await client.get("/site/open")).assert_ok()
    response = await client.get_json("/site/admin/panel")
    assert response.status_code in (401, 403)
    assert (await client.get("/site/open")).text == "open"


async def test_list_command_and_errors(folio, client, app, tmp_path):
    folio({"about": "x", "admin": "@middleware('auth')y"})

    async def run():
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(["folio:list"], out), out.stream.getvalue()

    code, out = await run()
    assert code == 0 and "/about" in out and "folio::" in out and "[auth]" in out
    app.make("folio").pages = []
    assert "No Folio pages" in (await run())[1]
    with pytest.raises(FolioError, match="not a valid page segment"):
        folio({"bad[seg": "x"})
    (tmp_path / "views" / "pages" / "bad[seg.blade.html").unlink()
    app.make("folio").mounts.clear()
    app.make("folio").route(str(tmp_path / "does-not-exist"))
    assert app.make("folio").register() == []
    app.make("folio").mounts.clear()
    await Post.create({"title": "x"})
    folio({"ghosts/[Ghost]": "x"})
    (await client.get_json("/ghosts/1")).assert_status(500)
    app.make("folio").mounts.clear()
    folio({"nomodels/[Path]": "x", "empty/[EmptyModule]": "x"})
    assert app.make("folio")._model("User").__name__ == "User"
    for name in ("Path", "EmptyModule", "Ghost"):
        with pytest.raises(FolioError, match=f"no model \\[{name}\\]"):
            app.make("folio")._model(name)


async def test_provider_options(tmp_path):
    from kitsune.folio import FolioServiceProvider
    from kitsune.foundation import Application

    (tmp_path / "p" / "resources" / "views" / "pages").mkdir(parents=True)
    (tmp_path / "p" / "resources" / "views" / "pages" / "hello.blade.html").write_text("hi")
    (tmp_path / "p" / "resources" / "views" / "elsewhere").mkdir()
    (tmp_path / "p" / "resources" / "views" / "elsewhere" / "other.blade.html").write_text("other")

    def build(options):
        app = Application.configure(tmp_path / "p").with_config({"session.driver": "array", **options}).create()
        app.register(FolioServiceProvider)
        return app

    assert [p.uri for p in build({}).make("folio").pages] == ["/hello"]
    assert build({"folio.enabled": False}).make("folio").pages == []
    assert [p.uri for p in build({"folio.mount": "resources/views/elsewhere", "folio.uri": "/x", "folio.middleware": {"*": ["web"]}}).make("folio").pages] == ["/x/other"]

    app = build({})
    app.make("folio").mounts.clear()
    app.make("folio").route("resources/views/elsewhere", "/mine")
    FolioServiceProvider(app).boot()                                                                     # mounts made before this provider booted are respected
    assert [p.uri for p in app.make("folio").pages] == ["/mine/other"]


def test_a_model_module_that_cannot_import_reports_why(app):
    with pytest.raises(ModuleNotFoundError, match="not_a_real_dependency"):
        app.make("folio")._model("NeedsMissing")
