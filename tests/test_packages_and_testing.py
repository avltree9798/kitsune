"""Package development (publish/views/translations/migrations/config), queued listeners, extra console commands and testing helpers."""
import io
import json
import os
from pathlib import Path

import pytest
from freezegun import freeze_time

from kitsune.console.command import Output
from kitsune.console.installer import create_project
from kitsune.facades import Event, Route, URL
from kitsune.foundation import Application, ServiceProvider
from kitsune.queue import Worker
from app.models.post import Post
from app.models.user import User

LOG: list = []


@pytest.fixture(autouse=True)
def reset():
    LOG.clear()


@pytest.fixture
def project(tmp_path):
    path = create_project("pkgproj", tmp_path)
    app = Application.configure(path).with_config({"session.driver": "array", "app.env": "testing"}).create()
    return app, path


async def shok(app, *argv):
    out = Output(io.StringIO(), colour=False)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


# ---- package development --------------------------------------------------------------------------------------------------------------------
def write_package(tmp_path):
    pkg = tmp_path / "blogpkg"
    (pkg / "views").mkdir(parents=True)
    (pkg / "views" / "post.html").write_text("<h1>package: {{ title }}</h1>")
    (pkg / "views" / "sub").mkdir()
    (pkg / "views" / "sub" / "deep.html").write_text("deep {{ x }}")
    (pkg / "lang" / "es").mkdir(parents=True)
    (pkg / "lang" / "es" / "ui.json").write_text(json.dumps({"title": "Título del paquete"}))
    (pkg / "migrations").mkdir()
    (pkg / "migrations" / "2024_06_01_000000_create_blog_things_table.py").write_text(
        "from kitsune.database import Migration\n\n\nclass CreateBlogThingsTable(Migration):\n"
        "    async def up(self, schema):\n        await schema.create('blog_things', lambda t: (t.id(), t.string('name')))\n\n"
        "    async def down(self, schema):\n        await schema.drop_if_exists('blog_things')\n")
    (pkg / "config.py").write_text("config = {'per_page': 25, 'nested': {'a': 1, 'b': 2}}\n")
    (pkg / "routes.py").write_text("from kitsune.facades import Route\nRoute.get('/pkg-route', lambda: {'from': 'package'})\n")
    (pkg / "stubs").mkdir()
    (pkg / "stubs" / "a.txt").write_text("A")
    (pkg / "stubs" / "b.txt").write_text("B")
    return pkg


class BlogProvider(ServiceProvider):
    pkg: Path

    def register(self):
        self.merge_config_from(str(self.pkg / "config.py"), "blog")

    def boot(self):
        self.load_views_from(str(self.pkg / "views"), "blog")
        self.load_translations_from(str(self.pkg / "lang"), "blog")
        self.load_migrations_from(str(self.pkg / "migrations"))
        self.load_migrations_from(str(self.pkg / "migrations"))                     # registering twice is harmless
        self.load_routes_from(str(self.pkg / "routes.py"))
        self.publishes({str(self.pkg / "config.py"): "config/blog.py", str(self.pkg / "stubs"): "resources/stubs/blog"}, "blog-assets")
        self.publishes({str(self.pkg / "config.py"): "config/blog-default.py"})
        self.commands([])


async def test_a_package_provider_contributes_config_views_translations_routes_and_migrations(app, client, tmp_path):
    pkg = write_package(tmp_path)
    BlogProvider.pkg = pkg
    app.make("config").set("blog", {"nested": {"b": 99}})                              # the application's own value wins
    app.register(BlogProvider)
    assert app.make("config").get("blog") == {"per_page": 25, "nested": {"a": 1, "b": 99}}
    views = app.make("view")
    assert views.exists("blog::post") and views.make("blog::post", {"title": "T"}).render() == "<h1>package: T</h1>" and views.make("blog::sub.deep", {"x": 1}).render() == "deep 1"
    assert not views.exists("blog::missing") and views.exists("welcome")                  # the app's own views still resolve
    override = Path(app.resource_path("views", "vendor", "blog"))
    override.mkdir(parents=True, exist_ok=True)
    try:
        (override / "post.html").write_text("<h1>overridden: {{ title }}</h1>")
        views.env.cache.clear()                                                         # compiled templates are cached per process
        assert views.make("blog::post", {"title": "T"}).render() == "<h1>overridden: T</h1>"   # app overrides win
    finally:
        import shutil

        shutil.rmtree(override.parent, ignore_errors=True)
    assert app.make("translator").get("blog::ui.title", locale="es") == "Título del paquete"
    (await client.get_json("/pkg-route")).assert_ok().assert_json({"from": "package"})
    assert app.migration_paths == [str(pkg / "migrations")]
    result = await client.shokunin("migrate")
    result.assert_successful().assert_see("create_blog_things_table")
    await client.assert_database_count("blog_things", 0)                               # the table exists: the package migration ran with the app's
    (await client.shokunin("migrate:status")).assert_see("create_blog_things_table").assert_see("create_users_table")
    (await client.shokunin("migrate:rollback", "--step=5")).assert_successful()


async def test_vendor_publish_lists_copies_skips_and_refuses_to_escape_the_project(project, tmp_path):
    app, path = project
    pkg = write_package(tmp_path)
    BlogProvider.pkg = pkg
    app.register(BlogProvider)
    code, text = await shok(app, "vendor:publish")
    assert code == 0 and "BlogProvider" in text and "blog-assets" in text
    assert (await shok(app, "vendor:publish", "--tag=nope"))[0] == 1
    code, text = await shok(app, "vendor:publish", "--tag=blog-assets")
    assert code == 0 and "Published 3 file(s)" in text
    assert (path / "config" / "blog.py").read_text().startswith("config") and (path / "resources/stubs/blog/a.txt").read_text() == "A" and (path / "resources/stubs/blog/b.txt").read_text() == "B"
    (path / "config" / "blog.py").write_text("# edited")
    assert "Skipped (exists)" in (await shok(app, "vendor:publish", "--tag=blog-assets"))[1] and (path / "config" / "blog.py").read_text() == "# edited"
    assert (await shok(app, "vendor:publish", "--tag=blog-assets", "--force"))[0] == 0 and (path / "config" / "blog.py").read_text().startswith("config")
    assert (await shok(app, "vendor:publish", "--provider=BlogProvider", "--all"))[0] == 0 and (path / "config" / "blog-default.py").exists()
    assert (await shok(app, "vendor:publish", "--provider=Nobody"))[0] == 1

    class Evil(ServiceProvider):
        def boot(self):
            self.publishes({str(pkg / "config.py"): "../outside.py"}, "evil")

    app.register(Evil)
    code, text = await shok(app, "vendor:publish", "--tag=evil")
    assert code == 1 and "Refusing to publish outside the project" in text and not (path.parent / "outside.py").exists()
    empty_app = Application.configure(tmp_path / "bare").with_config({"session.driver": "array"}).create()
    assert "No publishable assets" in (await shok(empty_app, "vendor:publish"))[1]


async def test_storage_link_creates_safe_symlinks(project):
    app, path = project
    code, text = await shok(app, "storage:link")
    assert code == 0 and (path / "public" / "storage").is_symlink() and os.path.realpath(path / "public/storage") == os.path.realpath(path / "storage/app/public")
    (path / "storage/app/public/hello.txt").write_text("hi")
    assert (path / "public/storage/hello.txt").read_text() == "hi"
    code, text = await shok(app, "storage:link")
    assert code == 1 and "already exists" in text
    assert (await shok(app, "storage:link", "--force"))[0] == 0
    app.make("config").set("filesystems.links", {"../escape": "storage/app/public", "public/x": "/etc"})
    code, text = await shok(app, "storage:link")
    assert code == 1 and text.count("Refusing to link outside the project") == 2 and not (path.parent / "escape").exists()


async def test_event_list_db_show_db_table_and_env(app, client):
    class L:
        pass

    class QL:
        should_queue = True

        async def handle(self, e):
            pass

    app.make("events").listen("some.event", L)
    app.make("events").listen(User, QL)
    out = (await client.shokunin("event:list")).assert_successful()
    out.assert_see("some.event").assert_see("L").assert_see("(queued)")
    app.make("events")._listeners.clear()
    (await client.shokunin("event:list")).assert_see("doesn't have any events")
    await User.create({"name": "D", "email": "d@example.com", "password": "x"})
    (await client.shokunin("db:show")).assert_see("Tables:").assert_see("users  (1 rows)")
    (await client.shokunin("db:table", "users")).assert_see("email").assert_see("Column")
    (await client.shokunin("db:table", "nope")).assert_failed().assert_see("doesn't exist")
    (await client.shokunin("env")).assert_see("[testing]")


# ---- queued listeners ----------------------------------------------------------------------------------------------------------------------------
class OrderPlaced:
    def __init__(self, order_id, when=None):
        self.order_id, self.when = order_id, when


class Mailer:
    should_queue = True
    queue = "listeners"
    tries = 2

    async def handle(self, event):
        LOG.append(("mailer", event.order_id))


class Inline:
    def handle(self, event):
        LOG.append(("inline", event.order_id))


class StringListener:
    should_queue = True

    def handle(self, a, b):
        LOG.append(("string", a, b))


async def test_queued_listeners_run_on_a_worker_and_inline_ones_run_now(app, client):
    app.make("config").set("queue.default", "memory")
    events = app.make("events")
    events.listen(OrderPlaced, Inline)
    events.listen(OrderPlaced, Mailer)
    events.listen("user.signed_up", StringListener)
    import datetime as dt

    await events.dispatch(OrderPlaced(5, dt.datetime(2024, 1, 2)))
    await events.dispatch("user.signed_up", "a", {"b": 1})
    assert LOG == [("inline", 5)] and await app.make("queue").size("listeners") == 1 and await app.make("queue").size() == 1
    await Worker(app).run(queues=["listeners", "default"], stop_when_empty=True, sleep=0.01)
    assert ("mailer", 5) in LOG and ("string", "a", {"b": 1}) in LOG


async def test_queued_listeners_only_load_registered_classes(app, client):
    from kitsune.events.queued import CallQueuedListener
    from kitsune.queue.job import JobSerialisationError

    events = app.make("events")
    events.listen(OrderPlaced, Mailer)
    job = CallQueuedListener(Mailer, OrderPlaced(1))
    job.listener_path = "os:system"
    with pytest.raises(JobSerialisationError, match="not a registered listener"):
        await job.handle()
    job = CallQueuedListener(Mailer, OrderPlaced(1))
    job.event_path = "test_packages_and_testing:Inline"                                   # a real class, but never registered as an event
    with pytest.raises(JobSerialisationError, match="not a registered event"):
        await job.handle()
    await CallQueuedListener(Mailer, OrderPlaced(9)).handle()
    assert LOG == [("mailer", 9)]
    local = type("L", (), {})
    local.__qualname__ = "f.<locals>.L"
    with pytest.raises(JobSerialisationError, match="inside a function"):
        CallQueuedListener(local, OrderPlaced(1))


# ---- extra generators --------------------------------------------------------------------------------------------------------------------------------
async def test_extra_generators_write_importable_code_and_refuse_bad_names(project):
    app, path = project
    expected = {
        ("make:job", "SyncInventory"): "app/jobs/sync_inventory.py", ("make:mail", "OrderShipped"): "app/mail/order_shipped.py",
        ("make:notification", "InvoicePaid"): "app/notifications/invoice_paid.py", ("make:rule", "Uppercase"): "app/rules/uppercase.py",
        ("make:observer", "User"): "app/observers/user_observer.py", ("make:scope", "Active"): "app/models/scopes/active_scope.py",
        ("make:exception", "PaymentFailed"): "app/exceptions/payment_failed.py", ("make:channel", "Orders"): "app/broadcasting/orders.py",
    }
    for (cmd, name), rel in expected.items():
        code, text = await shok(app, cmd, name)
        assert code == 0 and (path / rel).exists(), (cmd, text)
    import py_compile

    for rel in expected.values():
        py_compile.compile(str(path / rel), doraise=True)
    assert "OrderShipped" in (path / "app/mail/order_shipped.py").read_text() and 'view="mail.order_shipped"' in (path / "app/mail/order_shipped.py").read_text()
    assert "already exists" in (await shok(app, "make:job", "SyncInventory"))[1]
    assert (await shok(app, "make:job", "SyncInventory", "--force"))[0] == 0
    assert (await shok(app, "make:job", "../../evil"))[0] == 1 and not (path.parent / "evil.py").exists()
    code, text = await shok(app, "make:view", "admin.dashboard")
    assert code == 0 and (path / "resources/views/admin/dashboard.html").exists() and "Dashboard" in (path / "resources/views/admin/dashboard.html").read_text()
    assert (await shok(app, "make:view", "admin.dashboard"))[0] == 1 and (await shok(app, "make:view", "admin.dashboard", "--force"))[0] == 0
    assert (await shok(app, "make:view", "../../x"))[0] == 1 and (await shok(app, "make:view", "a b"))[0] == 1


# ---- testing helpers ------------------------------------------------------------------------------------------------------------------------------------
async def test_database_and_model_assertions(app, client):
    post = await Post.create({"title": "Kept", "published": True})
    await client.assert_database_has("posts", {"title": "Kept"})
    await client.assert_database_has(Post, {"title": "Kept", "published": True})
    await client.assert_database_missing("posts", {"title": "Nope"})
    await client.assert_database_count("posts", 1)
    await client.assert_model_exists(post)
    for failing in (client.assert_database_has("posts", {"title": "Nope"}), client.assert_database_missing("posts", {"title": "Kept"}),
                    client.assert_database_count("posts", 5), client.assert_database_empty("posts"), client.assert_model_missing(post)):
        with pytest.raises(AssertionError):
            await failing
    await post.delete()
    await client.assert_model_missing(post)
    await client.assert_database_empty("posts")
    with pytest.raises(AssertionError):
        await client.assert_model_exists(post)


async def test_soft_delete_assertions(app, client):
    from kitsune.database import Model, SoftDeletes
    from typing import Optional
    import datetime as dt

    schema = app.make("schema")
    await schema.drop_if_exists("softies")
    await schema.create("softies", lambda t: (t.id(), t.string("name"), t.timestamps(), t.soft_deletes()))

    class Softy(SoftDeletes, Model):
        __table__ = "softies"
        __fillable__ = ["name"]
        id: Optional[int] = None
        name: str
        created_at: Optional[dt.datetime] = None
        updated_at: Optional[dt.datetime] = None
        deleted_at: Optional[dt.datetime] = None

    live, gone = await Softy.create({"name": "live"}), await Softy.create({"name": "gone"})
    await gone.delete()
    await client.assert_soft_deleted(gone)
    await client.assert_soft_deleted("softies", {"name": "gone"})
    await client.assert_not_soft_deleted(live)
    await client.assert_not_soft_deleted("softies", {"name": "live"})
    with pytest.raises(AssertionError):
        await client.assert_soft_deleted(live)
    with pytest.raises(AssertionError):
        await client.assert_not_soft_deleted(gone)


async def test_with_session_without_middleware_seed_follow_redirects_and_console_results(app, client):
    await client.with_session({"status": "from-test", "login_web": None})
    Route.get("/flash-status", lambda request: {"status": request.session.get("status")}).middleware("web")
    (await client.get_json("/flash-status")).assert_json({"status": "from-test"})
    Route.post("/needs-csrf", lambda: {"ok": 1}).middleware("web", "auth")
    app.make("config").set("app.env", "production")
    (await client.post_json("/needs-csrf")).assert_status(419)                         # CSRF is enforced outside the testing env
    client.without_middleware("csrf", "auth")
    (await client.post_json("/needs-csrf")).assert_ok()
    client.with_middleware()
    (await client.post_json("/needs-csrf")).assert_status(419)
    client.without_middleware()                                                         # no arguments: every route middleware
    (await client.post_json("/needs-csrf")).assert_ok()
    client.with_middleware().follow_redirects()
    (await client.get("/old-path-that-redirects")).assert_not_found()
    Route.redirect("/hop", "/up")
    (await client.get("/hop")).assert_ok().assert_see("Application up")                # followed
    client.follow_redirects(False)
    (await client.get("/hop")).assert_redirect("/up")

    (await client.shokunin("route:list")).assert_successful().assert_see("/hop").assert_dont_see("zzz-not-a-route")
    (await client.shokunin("nonexistent")).assert_failed()
    with pytest.raises(AssertionError):
        (await client.shokunin("route:list")).assert_failed()
    with pytest.raises(AssertionError):
        (await client.shokunin("route:list")).assert_see("zzz-not-a-route")
    with pytest.raises(AssertionError):
        (await client.shokunin("route:list")).assert_dont_see("/hop")
    with pytest.raises(AssertionError):
        (await client.shokunin("route:list")).assert_exit_code(5)


async def test_with_session_for_other_drivers_and_seed(app, client):
    app.make("config").set("session.driver", "cookie")
    await client.with_session({"k": "v"})
    Route.get("/readk", lambda request: {"k": request.session.get("k")}).middleware("web")
    (await client.get_json("/readk")).assert_json({"k": "v"})


# ---- time travel with freezegun ------------------------------------------------------------------------------------------------------------------------
async def test_time_can_be_frozen_and_travelled_with_freezegun(app, client):
    Route.get("/ticket/{id}", lambda id: {"id": id}).middleware("signed").name("ticket")
    with freeze_time("2024-05-06 12:00:00") as clock:
        path = URL.temporary_signed_route("ticket", 3600, {"id": 1}, absolute=False)
        (await client.get_json(path)).assert_ok()
        clock.tick(delta=3000)
        (await client.get_json(path)).assert_ok()                                      # 50 minutes later: still valid
        clock.tick(delta=700)
        (await client.get_json(path)).assert_forbidden()                               # 61 minutes: expired
    with freeze_time("2024-05-06 12:00:30"):
        from kitsune.facades import Schedule

        hits = []
        Schedule.call(lambda: hits.append(1)).daily_at("12:00")
        await app.make("schedule").run_due()                                           # run_due() uses "now": which is frozen
        assert hits == [1]


async def test_seeding_from_a_test(app, client):
    await client.seed()
    await client.assert_database_has("posts", {"title": "Seeded post"})
    await client.seed("DatabaseSeeder")
    await client.assert_database_count("posts", 2)
