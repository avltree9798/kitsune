"""Scout against every engine: the database and collection engines, plus real Meilisearch and Typesense servers."""
import io
import secrets

import httpx
import pytest

from kitsune.console.command import Output
from kitsune.scout import ScoutManager, SearchBuilder
from kitsune.scout.engines import CollectionEngine, DatabaseEngine, Engine, MeilisearchEngine, NullEngine, SearchEngineError, TypesenseEngine
from app.models.article import Article

MEILI = {"host": "http://127.0.0.1:57700", "key": "masterkey123456", "wait": True,
         "index_settings": {"Article": {"filterableAttributes": ["published", "views", "title"], "sortableAttributes": ["views", "title"]}}}
TYPESENSE_SCHEMA = {"fields": [{"name": "title", "type": "string"}, {"name": "body", "type": "string"}, {"name": "published", "type": "bool"}, {"name": "views", "type": "int32"}],
                    "default_sorting_field": "views"}


@pytest.fixture(params=["database", "collection", "meilisearch", "typesense"])
async def engine_name(request, app, client):
    config = app.make("config")
    prefix = f"t{secrets.token_hex(4)}_"
    config.set("scout.driver", request.param)
    config.set("scout.prefix", prefix)
    config.set("scout.meilisearch", MEILI)
    config.set("scout.typesense", {"client": {"host": "127.0.0.1", "port": 58108, "protocol": "http", "api_key": "xyz"},
                                   "model_settings": {"Article": {"collection_schema": TYPESENSE_SCHEMA, "search_parameters": {"query_by": "title,body"}}}})
    app.make("scout")._engines.clear()
    yield request.param
    if request.param in ("meilisearch", "typesense"):
        try:
            await app.make("scout").engine().delete_index(Article.searchable_as())
        except SearchEngineError:
            pass


async def seed():
    rows = [("Kitsune framework", "A Laravel style framework for Python", True, 30), ("Pyloquent ORM", "Eloquent for Python with async", True, 20),
            ("Gardening basics", "Plant tomatoes in spring", False, 5), ("unlisted", "hidden entry", True, 1), ("Framework fatigue", "too many frameworks", True, 10)]
    return [await Article.create({"title": t, "body": b, "published": p, "views": v}) for t, b, p, v in rows]


async def test_saving_indexes_and_searching_maps_back_to_models(engine_name, app):
    created = await seed()
    found = await Article.search("framework").get()
    assert {a.title for a in found} == {"Kitsune framework", "Framework fatigue"} and all(isinstance(a, Article) for a in found)
    assert {a.title for a in await Article.search("hidden").get()} == ({"unlisted"} if engine_name == "database" else set())          # the database engine reads the table itself
    assert {a.title for a in await Article.search("tomatoes").get()} == {"Gardening basics"} and await Article.search("zzzzqqq").get() == []
    assert (await Article.search("python").first()).title in ("Kitsune framework", "Pyloquent ORM") and await Article.search("zzzzqqq").first() is None
    keys = await Article.search("tomatoes").keys()
    assert [str(k) for k in keys] == [str(created[2].id)]


async def test_filters_ordering_limits_and_pagination(engine_name):
    await seed()
    published = await Article.search("python").where("published", True).order_by("views", "desc").get()
    assert [a.title for a in published] == ["Kitsune framework", "Pyloquent ORM"]
    assert [a.title for a in await Article.search("python").order_by_desc("views").take(1).get()] == ["Kitsune framework"]
    assert [a.title for a in await Article.search("python").order_by("views").get()] == ["Pyloquent ORM", "Kitsune framework"]
    assert {a.title for a in await Article.search("framework").where_in("views", [30, 10]).get()} == {"Kitsune framework", "Framework fatigue"}
    assert {a.title for a in await Article.search("framework").where_not_in("views", [30]).get()} == {"Framework fatigue"}
    assert await Article.search("framework").where("published", False).get() == []
    page = await Article.search("python").order_by_desc("views").paginate(1, 2)
    assert page["total"] == 2 and page["per_page"] == 1 and page["current_page"] == 2 and page["last_page"] == 2 and [a.title for a in page["data"]] == ["Pyloquent ORM"]
    assert (await Article.search("python").paginate(15))["last_page"] == 1 and (await Article.search("zzzzqqq").paginate())["last_page"] == 1


async def test_updates_deletes_and_unsearchable_changes_follow_the_table(engine_name):
    articles = await seed()
    kitsune = articles[0]
    kitsune.title = "Renamed project"
    await kitsune.save()
    assert {a.title for a in await Article.search("renamed").get()} == {"Renamed project"} and await Article.search("kitsune").get() == []
    await kitsune.delete()
    assert await Article.search("renamed").get() == []
    unlisted = articles[3]
    unlisted.title = "now listed"
    await unlisted.save()
    assert "now listed" in {a.title for a in await Article.search("listed").get()}
    unlisted.title = "unlisted"
    await unlisted.save()
    if engine_name != "database":
        assert await Article.search("listed").get() == []                                                       # saving a model that stopped qualifying removes it from the index
    await articles[1].unsearchable()
    if engine_name in ("meilisearch", "typesense"):
        assert await Article.search("pyloquent").get() == []
    await articles[1].searchable()
    assert len(await Article.search("pyloquent").get()) == 1


async def test_import_flush_and_without_syncing(engine_name, app):
    manager = app.make("scout")
    created = await Article.without_syncing_to_search(seed)
    if engine_name in ("meilisearch", "typesense"):
        assert await Article.search("framework").get() == []                                                  # nothing was indexed while syncing was off
    assert manager.syncing is True
    assert await Article.make_all_searchable(2) == 5
    assert {a.title for a in await Article.search("tomatoes").get()} == {"Gardening basics"}
    await Article.remove_all_from_search()
    if engine_name in ("meilisearch", "typesense"):
        assert await Article.search("tomatoes").get() == []
    await Article.without_syncing_to_search(lambda: created[0].save())


async def test_query_callbacks_adjust_the_loading_query(engine_name):
    await seed()
    seen = []

    def callback(query, builder, text):
        seen.append(text)
        return query.where("views", ">", 15)

    found = await Article.search("python", callback).get()
    assert seen == ["python"] and {a.title for a in found} == {"Kitsune framework", "Pyloquent ORM"} and all(a.views > 15 for a in found)
    only_big = await Article.search("python").query_using(lambda q: q.where("views", ">", 25)).get()
    assert [a.title for a in only_big] == ["Kitsune framework"]
    paged = await Article.search("python", lambda q, b, t: q.where("views", ">", 25)).paginate(10)
    assert [a.title for a in paged["data"]] == ["Kitsune framework"]

    async def async_callback(query, builder, text):
        return query.where("views", "<", 25)

    assert {a.title for a in await Article.search("python", async_callback).get()} == {"Pyloquent ORM"}


async def test_empty_query_returns_everything_searchable(engine_name):
    await seed()
    assert len(await Article.search("").get()) == (5 if engine_name == "database" else 4)
    assert len(await Article.search("").take(2).get()) == 2


# ---- engine specifics -----------------------------------------------------------------------------------------------------------------------------
async def test_database_engine_treats_wildcards_literally_and_matches_every_word(app, client):
    app.make("config").set("scout.driver", "database")
    app.make("scout")._engines.clear()
    await Article.create({"title": "100% pure", "body": "snake_case names"})
    await Article.create({"title": "1000 pure", "body": "snakeXcase names"})
    assert [a.title for a in await Article.search("pure names").get()] == ["100% pure", "1000 pure"]
    assert len(await Article.search("%").get()) == 2 and len(await Article.search("_").get()) == 2                  # a bare wildcard is ignored, not interpreted
    assert len(await Article.search("snake_case").get()) == 2                                                  # the underscore is ignored: both bodies match
    assert await Article.search("pure absent").get() == []
    class NoText(Article):
        pass

    assert DatabaseEngine(app)._columns(Article) == ["title", "body"]


async def test_null_engine_and_unknown_engines_and_custom_engines(app, client):
    app.make("config").set("scout.driver", "null")
    app.make("scout")._engines.clear()
    await Article.create({"title": "hidden", "body": "x"})
    engine = app.make("scout").engine()
    assert isinstance(engine, NullEngine) and await Article.search("hidden").get() == [] and await Article.search("x").keys() == []
    assert (await Article.search("x").paginate())["total"] == 0 and await engine.search(SearchBuilder(Article, "x")) == []
    await engine.flush(Article)
    await engine.create_index("i", {})
    await engine.delete_index("i")
    app.make("config").set("scout.driver", "nonsense")
    with pytest.raises(ValueError, match="not supported"):
        app.make("scout").engine()
    scout = app.make("scout")

    class Custom(NullEngine):
        pass

    scout.extend("custom", lambda application: Custom())
    assert isinstance(scout.engine("custom"), Custom) and isinstance(scout.engine("custom"), Custom)
    with pytest.raises(NotImplementedError):
        await Engine().update([])
    for call in (Engine().delete([]), Engine().search(None), Engine().paginate(None, 1, 1), Engine().map(None, None, Article), Engine().flush(Article), Engine().create_index("i", {}), Engine().delete_index("i")):
        with pytest.raises(NotImplementedError):
            await call
    for call in (lambda: Engine().map_ids(None), lambda: Engine().get_total_count(None)):
        with pytest.raises(NotImplementedError):
            call()


async def test_collection_engine_matches_case_insensitively_across_attributes(app, client):
    app.make("config").set("scout.driver", "collection")
    app.make("scout")._engines.clear()
    await Article.create({"title": "Alpha", "body": "BETA gamma"})
    assert len(await Article.search("beta").get()) == 1 and len(await Article.search("ALPHA gamma").get()) == 1 and await Article.search("alpha delta").get() == []
    assert isinstance(app.make("scout").engine(), CollectionEngine)


async def test_meilisearch_and_typesense_report_errors(app, client):
    meili = MeilisearchEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"message": "bad key", "code": "invalid_api_key"}))))
    with pytest.raises(SearchEngineError, match="bad key") as caught:
        await meili.create_index("x", {})
    assert caught.value.status == 401 and caught.value.code == "invalid_api_key" and caught.value.engine == "Meilisearch"
    with pytest.raises(SearchEngineError, match="500"):
        await MeilisearchEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="500 boom")))).delete_index("x")
    typesense = TypesenseEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"message": "Forbidden"}))))
    with pytest.raises(SearchEngineError, match="Forbidden"):
        await typesense.create_index("x", {})
    with pytest.raises(SearchEngineError, match="model_settings"):
        TypesenseEngine(app)._settings(Article)
    failing_task = MeilisearchEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(202, json={"taskUid": 1}) if r.method != "GET" else httpx.Response(200, json={
        "status": "failed", "error": {"message": "index exists", "code": "index_already_exists"}}))))
    failing_task.wait = True
    with pytest.raises(SearchEngineError, match="index exists"):
        await failing_task.create_index("x", {})
    never = MeilisearchEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(202, json={"taskUid": 1}) if r.method != "GET" else httpx.Response(200, json={"status": "processing"}))))
    never.wait = True
    never_sleep = __import__("asyncio").sleep

    async def instant(seconds):
        return None

    import asyncio

    original = asyncio.sleep
    asyncio.sleep = instant
    try:
        with pytest.raises(SearchEngineError, match="did not finish"):
            await never.delete_index("x")
    finally:
        asyncio.sleep = original


async def test_typesense_import_failures_and_missing_collection_handling(app, client):
    app.make("config").set("scout.typesense", {"client": {"api_key": "xyz", "port": 58108}, "model_settings": {"Article": {"collection_schema": TYPESENSE_SCHEMA,
                                                                                                                    "search_parameters": {"query_by": "title"}}}})
    app.make("config").set("scout.prefix", f"t{secrets.token_hex(4)}_")
    engine = TypesenseEngine(app)
    await engine.flush(Article)                                                                                    # flushing a collection that does not exist is fine
    bad = Article(id=1, title="x", body="y", views=1)
    object.__setattr__(bad, "to_searchable_array", lambda: {"title": 5, "body": "y", "published": True, "views": "not-a-number"})
    with pytest.raises(SearchEngineError):
        await engine.update([bad])
    await engine.update([])
    await engine.delete([])
    await engine.delete_index(Article.searchable_as())


async def test_meilisearch_filter_literals_and_settings_sync(app, client):
    config = app.make("config")
    config.set("scout.meilisearch", {**MEILI, "wait": True})
    config.set("scout.prefix", f"t{secrets.token_hex(4)}_")
    config.set("scout.driver", "meilisearch")
    app.make("scout")._engines.clear()
    builder = SearchBuilder(Article, "x").where("title", 'quote"d').where("published", True).where("views", 3).where_in("title", ["a", "b"]).where_not_in("views", [1])
    assert MeilisearchEngine._filter(builder) == 'title = "quote\\"d" AND published = true AND views = 3 AND title IN ["a", "b"] AND views NOT IN [1]'
    assert MeilisearchEngine._filter(SearchBuilder(Article, "x").where("published", False)) == "published = false" and MeilisearchEngine._filter(SearchBuilder(Article, "x")) is None
    await Article.create({"title": "indexed", "body": "b"})
    out = Output(io.StringIO(), colour=False)
    assert await app.make("console").run(["scout:sync-index-settings"], out) == 0 and "synced successfully" in out.stream.getvalue()
    settings = await app.make("scout").engine()._request("GET", f"/indexes/{Article.searchable_as()}/settings")
    assert "published" in settings["filterableAttributes"]
    await app.make("scout").engine().delete_index(Article.searchable_as())


async def test_commands_and_queued_indexing(app, client):
    config = app.make("config")
    config.set("scout.driver", "collection")
    app.make("scout")._engines.clear()

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    await Article.without_syncing_to_search(lambda: Article.create({"title": "cmd one"}))
    code, text = await run("scout:import", "Article", "--chunk=1")
    assert code == 0 and "1 record(s)" in text
    assert (await run("scout:import", "app.models.article.Article"))[0] == 0
    assert (await run("scout:flush", "Article"))[0] == 0
    assert (await run("scout:index", "things", "--key=id"))[0] == 0 and (await run("scout:delete-index", "things"))[0] == 0
    code, text = await run("scout:sync-index-settings")
    assert code == 0 and "does not support index settings" in text
    config.set("scout.queue", True)
    config.set("queue.default", "memory")
    from kitsune.queue import Worker

    article = await Article.create({"title": "queued title"})
    assert await app.make("queue").size() >= 1
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    assert {a.title for a in await Article.search("queued").get()} == {"queued title"}
    unlisted = await Article.create({"title": "unlisted"})
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    await article.delete()
    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    assert await Article.search("queued").get() == []
    config.set("scout.queue", False)
    await app.make("scout").make_searchable([])
    await app.make("scout").remove_from_search([])
    assert isinstance(app.make("scout"), ScoutManager)


async def test_defaults_for_models_that_only_mix_in_searchable(app, client):
    from typing import Optional

    from kitsune.database import Model
    from kitsune.scout import Searchable

    class Plain(Searchable, Model):
        __table__ = "posts"
        __fillable__ = ["title", "body", "password_note"]

        id: Optional[int] = None
        title: str
        body: str = ""
        user_id: Optional[int] = None

    app.make("config").set("scout.driver", "collection")
    app.make("scout")._engines.clear()
    plain = await Plain.create({"title": "Plain old title", "body": "text"})
    assert plain.should_be_searchable() is True and plain.to_searchable_array()["title"] == "Plain old title" and "password" not in plain.to_searchable_array()
    assert plain.scout_key() == plain.id and Plain.scout_key_name() == "id" and Plain.searchable_as() == "posts"
    app.make("config").set("scout.prefix", "tenant_")
    assert Plain.searchable_as() == "tenant_posts"
    assert [p.title for p in await Plain.search("plain").get()] == ["Plain old title"]

    class Composite(Plain):
        __primary_key__ = ["a", "b"]

    assert Composite.scout_key_name() == "a"


async def test_builder_options_and_index_overrides_reach_the_engine(app, client):
    seen = []

    class Recording(NullEngine):
        async def search(self, builder):
            seen.append((builder.index, builder.options, builder.query))
            return []

    app.make("scout").extend("recording", lambda application: Recording())
    app.make("config").set("scout.driver", "recording")
    await Article.search("q").within("other_index").with_(attributesToHighlight=["title"]).get()
    assert seen == [("other_index", {"attributesToHighlight": ["title"]}, "q")]


async def test_soft_deleted_rows_stay_indexed_when_configured_and_restores_reindex(app, client):
    from kitsune.scout import ScoutObserver

    app.make("config").set("scout.driver", "collection")
    app.make("scout")._engines.clear()
    removed = []

    class Recorder(NullEngine):
        async def update(self, models):
            removed.append(("update", [m.title for m in models]))

        async def delete(self, models):
            removed.append(("delete", [m.title for m in models]))

    app.make("scout").extend("recorder", lambda application: Recorder())
    app.make("config").set("scout.driver", "recorder")
    article = await Article.create({"title": "soft"})
    app.make("config").set("scout.soft_delete", True)

    class Softly:
        deleted_at = None
        title = "soft"

        def should_be_searchable(self):
            return True

    observer = ScoutObserver()
    await observer.deleted(Softly())                                                                       # soft-delete mode: the index keeps the row
    app.make("config").set("scout.soft_delete", False)
    await observer.deleted(Softly())
    await observer.restored(article)
    await Article.without_syncing_to_search(lambda: observer.deleted(article))
    assert removed == [("update", ["soft"]), ("delete", ["soft"]), ("update", ["soft"])]


async def test_engine_edge_cases(app, client):
    typesense = TypesenseEngine(app)
    assert TypesenseEngine._filter(SearchBuilder(Article, "x").where("title", "a b").where("published", False).where("views", 3).where_in("views", [1, 2]).where_not_in("title", ["x"])) \
        == "title:=`a b` && published:=false && views:=3 && views:=[1,2] && title:!=[`x`]"
    assert TypesenseEngine._filter(SearchBuilder(Article, "x").where("published", True)) == "published:=true" and TypesenseEngine._filter(SearchBuilder(Article, "x")) is None
    assert typesense.get_total_count({"found": 3}) == 3 and typesense.map_ids({"hits": [{"document": {"id": "7"}}]}) == ["7"]
    meili = MeilisearchEngine(app)
    assert meili.get_total_count({"totalHits": 9}) == 9 and meili.get_total_count({"estimatedTotalHits": 4}) == 4 and meili.get_total_count({"hits": [1, 2]}) == 2
    assert meili.map_ids({"hits": [{"id": 4, "t": "x"}, {"t": "y"}]}) == [4, "y"]
    await meili.update([])
    await meili.delete([])
    await TypesenseEngine(app).delete([])
    assert await DatabaseEngine(app)._models_for_ids(SearchBuilder(Article, ""), [], Article) == []
    explicit = {"sortableAttributes": ["views"], "rankingRules": ["words"]}
    sent = []
    custom = MeilisearchEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200, json={}))))
    await custom.update_index_settings("i", explicit)
    await custom.update_index_settings("i", {"filterableAttributes": ["a"]})
    assert __import__("json").loads(sent[0].content)["rankingRules"] == ["words"] and "rankingRules" not in __import__("json").loads(sent[1].content)
    bodyless = TypesenseEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500, text="plain failure"))))
    with pytest.raises(SearchEngineError, match="plain failure"):
        await bodyless.delete_index("x")
    errors = TypesenseEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503, json={"message": "overloaded"}))))
    app.make("config").set("scout.typesense", {"model_settings": {"Article": {"collection_schema": TYPESENSE_SCHEMA, "search_parameters": {"query_by": "title"}}}})
    errors = TypesenseEngine(app, errors._client)
    with pytest.raises(SearchEngineError, match="overloaded"):
        await errors._search(SearchBuilder(Article, "x"), {})
    with pytest.raises(SearchEngineError, match="overloaded"):
        await errors._request_status("GET", "/collections/x")
    with pytest.raises(SearchEngineError, match="overloaded"):
        await MeilisearchEngine(app, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503, json={"message": "overloaded", "code": "x"}))))._search(SearchBuilder(Article, "x"), {})
    no_columns = DatabaseEngine(app)
    no_columns._columns = lambda model: []
    app.make("config").set("scout.driver", "database")
    assert isinstance(await no_columns.search(SearchBuilder(Article, "anything")), list)


async def test_provider_keeps_the_applications_own_scout_settings(tmp_path):
    from kitsune.foundation import Application

    app = Application.configure(tmp_path / "preset").with_config({"session.driver": "array", "scout.driver": "meilisearch", "scout.prefix": "x_", "scout.queue": True,
                                                                  "scout.soft_delete": True, "scout.chunk": {"searchable": 5}}).create()
    app.register("kitsune.scout.ScoutServiceProvider")
    config = app.make("config")
    assert (config.get("scout.driver"), config.get("scout.prefix"), config.get("scout.queue"), config.get("scout.soft_delete"), config.get("scout.chunk.searchable")) == ("meilisearch", "x_", True, True, 5)


async def test_engines_that_return_ids_as_text_or_junk_still_map_to_models(app, client):
    created = await Article.create({"title": "idmap", "body": "b"})
    engine = DatabaseEngine(app)
    builder = SearchBuilder(Article, "")
    assert [a.id for a in await engine._models_for_ids(builder, [str(created.id), "not-a-number", created.id], Article)] == [created.id, created.id]
    assert await engine._models_for_ids(builder, ["junk", "more-junk"], Article) == []
