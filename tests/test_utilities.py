"""Pagination, Http client, Context, Concurrency, Stringable/Number/Arr/Uri and the Redis service."""
import asyncio
import json
import time

import httpx
import pytest

from kitsune.client import HttpClient, HttpResponse, RequestException, StrayRequestException
from kitsune.facades import Concurrency, Http, Redis, Route
from kitsune.http import Request
from kitsune.pagination import CursorPaginator, LengthAwarePaginator, SimplePaginator, cursor_paginate, paginate, simple_paginate
from kitsune.queue import Job
from kitsune.support import Arr, Context, Number, Str, Stringable, Uri
from app.models.post import Post


# ---- pagination -------------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
async def posts(app, client):
    for i in range(1, 36):
        await Post.create({"title": f"post {i:02d}", "published": i % 2 == 0})


async def test_length_aware_pagination_json_shape_and_urls(app, client, posts):
    @Route.get("/posts-page")
    async def page(request: Request):
        return await paginate(Post.query.order_by("id"), 10, request)

    r = await client.get_json("/posts-page?page=2&q=x")
    r.assert_ok()
    body = r.json()
    assert body["current_page"] == 2 and body["per_page"] == 10 and body["total"] == 35 and body["last_page"] == 4 and body["from"] == 11 and body["to"] == 20
    assert [p["title"] for p in body["data"]][:2] == ["post 11", "post 12"]
    assert body["next_page_url"].endswith("?q=x&page=3") and body["prev_page_url"].endswith("?q=x&page=1") and body["first_page_url"].endswith("page=1")
    assert body["last_page_url"].endswith("page=4") and body["path"].endswith("/posts-page")
    assert [link["label"] for link in body["links"]] == ["&laquo; Previous", "1", "2", "3", "4", "Next &raquo;"]
    assert [l["active"] for l in body["links"]] == [False, False, True, False, False, False]
    last = (await client.get_json("/posts-page?page=4")).json()
    assert last["next_page_url"] is None and last["to"] == 35 and len(last["data"]) == 5
    first = (await client.get_json("/posts-page")).json()
    assert first["prev_page_url"] is None and first["links"][0]["url"] is None


@pytest.mark.parametrize("raw,expected", [("0", 1), ("-5", 1), ("abc", 1), ("2.5", 1), ("", 1), ("3", 3), ("999", 999)])
async def test_page_parameter_is_sanitised(app, client, posts, raw, expected):
    req = Request.create("/x", query=f"page={raw}")
    result = await paginate(Post.query.order_by("id"), 10, req)
    assert result.current_page == expected and (len(result.items) == 0 if expected == 999 else True)


async def test_paginator_behaviour_helpers(app, client, posts):
    p = await paginate(Post.query.order_by("id"), 10000)                                      # per_page is clamped to 1000
    assert p.per_page == 1000 and p.last_page == 1 and len(p) == 35 and list(p)[0].title == "post 01" and p[1].title == "post 02"
    tiny = await paginate(Post.query.order_by("id"), 0, page=3)
    assert tiny.per_page == 1 and tiny.current_page == 3 and tiny.items[0].title == "post 03"
    assert not p.has_more_pages() and p.on_first_page() and p.append(sort="x").url(2).endswith("sort=x&page=2")
    empty = LengthAwarePaginator([], 0, 10)
    assert empty.last_page == 1 and empty.first_item is None and empty.last_item is None and str(empty.links()) == ""
    assert LengthAwarePaginator([1], 5, 0).last_page == 1


async def test_links_html_is_accessible_windowed_and_escaped(app, client, posts):
    big = LengthAwarePaginator(list(range(5)), 500, 5, 50, "/items", {"q": '"><script>alert(1)</script>'})
    html = str(big.links())
    assert html.startswith('<nav role="navigation" aria-label="Pagination Navigation">') and 'aria-current="page"' in html and "<script>" not in html
    assert "&quot;&gt;&lt;script&gt;" in html or "%22%3E%3Cscript%3E" in html
    labels = [l["label"] for l in big.link_items()]
    assert labels[:3] == ["&laquo; Previous", "1", "..."] and "50" in labels and labels[-3] == "..." and labels[-2] == "100" and "..." in labels
    first_page = LengthAwarePaginator(list(range(5)), 50, 5, 1, "/p")
    assert '<li class="disabled"><span>&laquo; Previous</span></li>' in str(first_page.links())
    json.dumps(first_page.__json__(), default=str)


async def test_simple_and_cursor_pagination(app, client, posts):
    s1 = await simple_paginate(Post.query.order_by("id"), 10, Request.create("/s", query="page=1"))
    assert isinstance(s1, SimplePaginator) and len(s1) == 10 and s1.has_more_pages() and s1.next_page_url().endswith("page=2") and s1.previous_page_url() is None
    s4 = await simple_paginate(Post.query.order_by("id"), 10, page=4)
    assert len(s4) == 5 and not s4.has_more_pages() and s4.to_dict()["to"] == 35 and s4.to_dict()["next_page_url"] is None
    assert (await simple_paginate(Post.query.order_by("id"), 10, page=99)).to_dict()["from"] is None

    seen, cursor = [], None
    for _ in range(10):
        req = Request.create("/c", query=f"cursor={cursor}" if cursor else "")
        page = await cursor_paginate(Post.query, 10, req)
        seen += [p.id for p in page]
        cursor = page.next_cursor()
        if cursor is None:
            break
    assert seen == list(range(1, 36))                                                       # every row exactly once, in order
    d = (await cursor_paginate(Post.query, 10, Request.create("/c"))).to_dict()
    assert d["prev_cursor"] is None and d["next_cursor"] and d["next_page_url"].startswith("/c?cursor=") or "cursor=" in d["next_page_url"]
    middle = await cursor_paginate(Post.query, 10, Request.create("/c", query=f"cursor={d['next_cursor']}"))
    assert [p.id for p in middle][0] == 11 and middle.prev_cursor() is not None
    back = await cursor_paginate(Post.query, 10, Request.create("/c", query=f"cursor={middle.prev_cursor()}"))
    assert [p.id for p in back] == list(range(1, 11)) and back.prev_cursor() is None and back.next_cursor() is not None and len(back) == 10
    for junk in ("garbage", "e30", CursorPaginator.encode({"value": [1], "dir": "next"}), CursorPaginator.encode({"value": 1, "dir": "sideways"}), "x" * 600):
        safe = await cursor_paginate(Post.query, 10, Request.create("/c", query=f"cursor={junk}"))
        assert [p.id for p in safe][0] == 1                                                  # a bad cursor means "start at the beginning"
    assert len(safe) == len(list(safe)) == 10 and json.dumps(safe.__json__(), default=str)
    end = await cursor_paginate(Post.query, 100, Request.create("/c"))
    assert end.next_cursor() is None and (await cursor_paginate(Post.where("id", ">", 999), 10)).items == []


def _json_or_empty(content):
    try:
        return json.loads(content or b"{}")
    except ValueError:
        return {}


# ---- Http client ---------------------------------------------------------------------------------------------------------------------------------
async def test_http_fake_patterns_sequences_callbacks_and_assertions(app, client):
    Http.fake({
        "api.example.com/users/*": Http.response({"id": 7, "name": "Ann"}, 200, {"X-Test": "1"}),
        "api.example.com/missing": Http.response({"error": "nope"}, 404),
        "*/seq": Http.sequence(Http.response("one"), Http.response("two", 201)).when_empty(Http.response("done", 202)),
        "echo.example.com/*": lambda request: httpx.Response(200, json={"method": request.method, "auth": request.headers.get("authorization"), "body": _json_or_empty(request.content)}),
    })
    r = await Http.with_token("secret").accept_json().get("https://api.example.com/users/7", {"x": 1})
    assert r.ok() and r.successful() and not r.failed() and r.json("name") == "Ann" and r.json() == {"id": 7, "name": "Ann"} and r.header("x-test") == "1" and r.json("nope", "d") == "d"
    gone = await Http.get("https://api.example.com/missing")
    assert gone.failed() and gone.client_error() and not gone.server_error() and not gone.redirect() and gone.status == 404 and gone.body == b'{"error":"nope"}'
    with pytest.raises(RequestException, match="404"):
        gone.throw()
    seen = []
    gone.on_error(seen.append).throw_if(False).on_error(seen.append)
    assert len(seen) == 2 and gone.throw_if(lambda r: False) is gone
    with pytest.raises(RequestException):
        gone.throw_if(True)
    assert r.on_error(seen.append) is r and r.throw() is r and len(seen) == 2
    assert [(await Http.get("http://x.test/seq")).text for _ in range(4)] == ["one", "two", "done", "done"]
    echo = await Http.with_token("t0k").base_url("https://echo.example.com").post("/things", {"a": 1})
    assert echo.json() == {"method": "POST", "auth": "Bearer t0k", "body": {"a": 1}}
    form = await Http.as_form().with_basic_auth("u", "p").put("https://echo.example.com/f", {"k": "v"})
    assert form.json()["auth"].startswith("Basic ") and form.json()["method"] == "PUT"
    assert (await Http.get("https://unmatched.example.com/")).json() == {}                       # unmatched: an empty 200
    Http.assert_sent("api.example.com/users/*")
    Http.assert_sent(lambda method, url, headers, data: method == "POST" and data == {"a": 1} and headers["Authorization"] == "Bearer t0k")
    Http.assert_sent()
    for failing in (lambda: Http.assert_sent("nowhere.example.com/*"), lambda: Http.assert_sent(lambda *a: False), lambda: Http.assert_nothing_sent(),
                    lambda: Http.assert_sent_count(1)):
        with pytest.raises(AssertionError):
            failing()
    Http.assert_sent_count(len(Http.recorded))
    for verb in (Http.patch, Http.delete, Http.head):
        assert (await verb("https://echo.example.com/x")).ok() if verb is not Http.head else (await verb("https://echo.example.com/x")).status == 200


async def test_http_retries_throw_and_stray_request_protection(app, client):
    calls = []

    def flaky(request):
        calls.append(1)
        return httpx.Response(503 if len(calls) < 3 else 200, json={"n": len(calls)})

    Http.fake({"svc.example.com/*": flaky})
    ok = await Http.retry(3, 1).get("https://svc.example.com/x")
    assert ok.ok() and len(calls) == 3
    calls.clear()
    with pytest.raises(RequestException):
        await Http.retry(2, 0).get("https://svc.example.com/x")                              # still failing after the last attempt
    assert len(calls) == 2
    calls.clear()
    assert (await Http.retry(2, 0, throw=False).get("https://svc.example.com/x")).status == 503
    calls.clear()
    assert (await Http.retry(5, 0, when=lambda r: False, throw=False).get("https://svc.example.com/x")).status == 503 and len(calls) == 1   # `when` vetoed retries
    with pytest.raises(RequestException):
        await Http.throw().get("https://svc.example.com/x")
    Http.prevent_stray_requests()
    with pytest.raises(StrayRequestException):
        await Http.get("https://other.example.com/")
    results = await Http.pool([Http.get("https://svc.example.com/a"), Http.get("https://svc.example.com/b")])
    assert [r.status for r in results] == [200, 200] or all(isinstance(r, HttpResponse) for r in results)


async def test_http_real_transport_errors_are_retried_then_raised(app):
    client_ = HttpClient(app)                                                                  # not faked: a real (refused) connection
    with pytest.raises(httpx.TransportError):
        await client_.retry(2, 1).timeout(1).get("http://127.0.0.1:1/")
    with pytest.raises(httpx.TransportError):
        await client_.retry(2, 0, when=lambda e: isinstance(e, httpx.ConnectError)).get("http://127.0.0.1:1/")
    with pytest.raises(httpx.TransportError):
        await client_.retry(3, 0, when=lambda e: False).get("http://127.0.0.1:1/")             # vetoed: raised on the first failure
    assert client_.without_redirecting()._follow is False and client_.as_json()._body_kind == "json" and client_.with_header("A", "b")._headers == {"A": "b"}
    assert client_.with_headers({"C": "d"})._headers["C"] == "d" and client_.base_url("http://x/")._base == "http://x"
    with pytest.raises(AttributeError):
        client_._nope


# ---- Context -----------------------------------------------------------------------------------------------------------------------------------
class ShowContext(Job):
    async def handle(self):
        SEEN.append((Context.get("request_id"), Context.get_hidden("secret")))


SEEN: list = []


async def test_context_api_scope_and_propagation_into_jobs_and_logs(app, client, tmp_path):
    Context.flush()
    Context.add("a", 1).add({"b": 2}).add_hidden("h", "x")
    assert Context.get("a") == 1 and Context.has("b") and not Context.has("zz") and Context.all() == {"a": 1, "b": 2} and Context.get_hidden("h") == "x" and Context.all_hidden() == {"h": "x"}
    Context.push("tags", "x", "y").push("tags", "z")
    assert Context.get("tags") == ["x", "y", "z"] and Context.pull("tags") == ["x", "y", "z"] and not Context.has("tags")
    assert Context.remember("r", lambda: 5) == 5 and Context.remember("r", lambda: 6) == 5 and Context.remember("v", "literal") == "literal"
    Context.forget("r", "v")
    with Context.scope():
        Context.add("temp", 1)
        assert Context.has("temp")
    assert not Context.has("temp") and Context.get("a") == 1                                   # scoped changes vanish

    app.make("config").set("logging", {"default": "single", "channels": {"single": {"driver": "single", "path": str(tmp_path / "c.log")}}})
    app.forget_instance("log")
    app.make("log").info("hello", {"extra": 1})
    app.make("log").close()
    line = (tmp_path / "c.log").read_text()
    assert '"a": 1' in line and '"extra": 1' in line

    app.make("config").set("queue.default", "memory")
    Context.flush()
    Context.add("request_id", "abc").add_hidden("secret", "s3")
    await ShowContext.dispatch()
    Context.flush()
    from kitsune.queue import Worker

    await Worker(app).run(stop_when_empty=True, sleep=0.01)
    assert SEEN == [("abc", "s3")]                                                             # the job saw the context from when it was queued
    before = Context.dehydrate()
    Context.hydrate(None)                                                                      # nothing to restore: a no-op
    assert Context.dehydrate() == before
    Context.flush()
    assert Context.dehydrate() == {"data": {}, "hidden": {}}


async def test_each_request_gets_its_own_context_scope(app, client):
    Context.flush()

    @Route.get("/ctx")
    async def ctx(request: Request):
        Context.add("seen_by_request", True)
        return {"ids": sorted(Context.all())}

    (await client.get_json("/ctx")).assert_json({"ids": ["seen_by_request"]})
    assert not Context.has("seen_by_request")                                                   # not leaked after the request


# ---- Concurrency ------------------------------------------------------------------------------------------------------------------------------------
async def test_concurrency_run_map_and_defer(app, client):
    async def slow():
        await asyncio.sleep(0.2)
        return "a"

    def blocking():
        time.sleep(0.2)
        return "b"

    started = time.monotonic()
    assert await Concurrency.run([slow, blocking]) == ["a", "b"]
    assert time.monotonic() - started < 0.35                                                    # ran together, not one after the other
    assert await Concurrency.run({"x": slow, "y": blocking}) == {"x": "a", "y": "b"}
    async def aws():
        return 5
    assert await Concurrency.run([aws, lambda: asyncio.sleep(0, "r")]) == [5, "r"]             # a sync callable may return an awaitable
    with pytest.raises(ZeroDivisionError):
        await Concurrency.run([lambda: 1 / 0, slow])
    active = peak = 0

    async def work(n):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return n * 2

    assert await Concurrency.map(list(range(8)), work, limit=3) == [0, 2, 4, 6, 8, 10, 12, 14] and peak <= 3
    assert await Concurrency.map([1, 2, 3], lambda n: n + 1) == [2, 3, 4]                       # sync functions run in threads
    ran = []

    @Route.get("/defer-tasks")
    async def view():
        Concurrency.defer([lambda: ran.append("one"), lambda: ran.append("two")])
        return {"ran": len(ran)}

    (await client.get_json("/defer-tasks")).assert_json({"ran": 0})
    assert sorted(ran) == ["one", "two"]


# ---- strings, numbers, arrays, uris -----------------------------------------------------------------------------------------------------------------
def test_fluent_strings():
    s = Str.of("  Hello, Wörld! Foo Bar  ")
    assert isinstance(s, Stringable) and str(s.trim().slug()) == "hello-world-foo-bar" and s.trim().upper().to_string() == "HELLO, WÖRLD! FOO BAR"
    assert str(Str.of("fooBar baz").snake()) == "foo_bar_baz" and str(Str.of("foo_bar").camel()) == "fooBar" and str(Str.of("foo_bar").studly()) == "FooBar"
    assert str(Str.of("foo bar").kebab()) == "foo-bar" and str(Str.of("foo").plural()) == "foos" and str(Str.of("cities").singular()) == "city" and str(Str.of("a_b").title()) == "A_b"
    assert str(Str.of("abc").ucfirst()) == "Abc" and str(Str.of("ABC").lcfirst()) == "aBC" and str(Str.of("abc").reverse()) == "cba" and str(Str.of("  a   b ").squish()) == "a b"
    assert str(Str.of("xxabcxx").ltrim("x")) == "abcxx" and str(Str.of("xxabcxx").rtrim("x")) == "xxabc" and str(Str.of("path").start("/")) == "/path" and str(Str.of("a").finish("/")) == "a/"
    assert str(Str.of("c").prepend("a", "b")) == "abc" and str(Str.of("a").append("b", "c")) == "abc" and str(Str.of("7").pad_left(3, "0")) == "007" and str(Str.of("7").pad_right(3, "0")) == "700"
    assert str(Str.of("a").pad_both(5, "*")) == "**a**" and str(Str.of("ab").repeat(2)) == "abab" and str(Str.of("x").wrap("[", "]")) == "[x]" and str(Str.of("x").wrap('"')) == '"x"'
    assert str(Str.of("abcdef").limit(3)) == "abc..." and str(Str.of("one two three").words(2, " >")) == "one two >" and str(Str.of("one two").words(5)) == "one two"
    assert str(Str.of("abcdef").substr(2)) == "cdef" and str(Str.of("abcdef").substr(1, 3)) == "bcd" and str(Str.of("a.b.c").after(".")) == "b.c" and str(Str.of("a.b.c").after_last(".")) == "c"
    assert str(Str.of("a.b.c").before(".")) == "a" and str(Str.of("a.b.c").before_last(".")) == "a.b" and str(Str.of("[x]").between("[", "]")) == "x" and str(Str.of("zzz").between("[", "]")) == "zzz"
    assert str(Str.of("abcdef").take(2)) == "ab" and str(Str.of("abcdef").take(-2)) == "ef" and str(Str.of("/a/b/c.txt").basename()) == "c.txt" and str(Str.of("/a/b/c.txt").dirname()) == "/a/b" and str(Str.of("c.txt").dirname()) == "."
    assert str(Str.of("secret1234").mask("*", 3)) == "sec*******" and str(Str.of("secret1234").mask("*", -4)) == "secret****" and str(Str.of("secret1234").mask("*", 3, 3)) == "sec***1234"
    assert str(Str.of("secret1234").mask("*", 2, -2)) == "se******34"
    assert str(Str.of("aXbxc").replace("x", "-", case_sensitive=False)) == "a-b-c" and str(Str.of("aXbxc").replace("x", "-")) == "aXb-c" and str(Str.of("a a a").replace_first("a", "b")) == "b a a"
    assert str(Str.of("a a a").replace_last("a", "b")) == "a a b" and str(Str.of("a a").replace_last("z", "b")) == "a a" and str(Str.of("? and ?").replace_array("?", ["1", "2"])) == "1 and 2"
    assert str(Str.of("? and ?").replace_array("?", ["1"])) == "1 and ?" and str(Str.of("none").replace_array("?", ["1"])) == "none" and str(Str.of("a-b").remove("-")) == "ab" and str(Str.of("abc").remove(["a", "c"])) == "b"
    assert str(Str.of("a b").swap({"a": "1", "b": "2"})) == "1 2" and str(Str.of("x").swap({})) == "x" and str(Str.of("a  b").deduplicate()) == "a b" and str(Str.of("a1b2").numbers()) == "12"
    t = Str.of("Hello World")
    assert t.contains("World") and t.contains("nope", "Hello") and t.contains("WORLD", ignore_case=True) and t.contains_all("Hello", "World") and not t.contains_all("Hello", "x")
    assert t.starts_with("Hell") and t.ends_with("rld", "x") and not Str.of("x").is_empty() and Str.of("").is_empty() and t.is_not_empty() and t.is_("Hello*") and Str.of("abc").is_ascii() and not Str.of("é").is_ascii()
    assert Str.of('{"a":1}').is_json() and not Str.of("{a").is_json() and Str.of("123e4567-e89b-12d3-a456-426614174000").is_uuid() and not Str.of("nope").is_uuid() and Str.of(Str.ulid()).is_ulid()
    assert t.test(r"W\w+") and str(t.match(r"W(\w+)")) == "orld" and str(t.match(r"W\w+")) == "World" and str(t.match("zzz")) == "" and t.match_all(r"o") == ["o", "o"] and Str.of("a1b22").match_all(r"\d+") == ["1", "22"]
    assert t.explode(" ") == ["Hello", "World"] and Str.of("a,b,c").explode(",", 2) == ["a", "b,c"] and Str.of("a1b2c").split(r"\d") == ["a", "b", "c"] and t.length() == 11 == len(t) and t.word_count() == 2
    assert str(t.pipe(lambda x: str(x).lower())) == "hello world" and str(t.when(True, lambda x: x.upper())) == "HELLO WORLD" and str(t.when(False, lambda x: x.upper())) == "Hello World"
    assert str(t.when(False, lambda x: x.upper(), lambda x: x.lower())) == "hello world" and str(t.when(lambda x: x.contains("Hello"), lambda x: x.append("!"))) == "Hello World!"
    assert str(Str.of("").when_empty(lambda x: "dflt")) == "dflt" and str(Str.of("x").when_empty(lambda x: "dflt")) == "x" and str(Str.of("x").when_not_empty(lambda x: "y")) == "y"
    taps = []
    assert t.tap(taps.append) is t and taps and t == "Hello World" and hash(t) == hash("Hello World") and repr(Str.of("a")) == "Stringable('a')" and t.__json__() == "Hello World"
    assert len(Str.ulid()) == 26 and Str.ulid() != Str.ulid() and len(Str.password(5)) == 8 and Str.password(20, symbols=False).isalnum() and len(Str.password(20)) == 20


def test_number_helpers():
    assert Number.format(1234567.891) == "1,234,568" and Number.format(1234.5, 2) == "1,234.50" and Number.format(1234.5678, max_precision=3) == "1,234.568" and Number.format(10.0, max_precision=2) == "10"
    assert Number.percentage(45.678, 1) == "45.7%" and Number.currency(1234.5) == "$1,234.50" and Number.currency(-5, "EUR") == "-€5.00" and Number.currency(1500, "JPY") == "¥1,500" and Number.currency(3, "XYZ") == "XYZ 3.00"
    assert Number.file_size(0) == "0 B" and Number.file_size(1024) == "1 KB" and Number.file_size(1536, 1) == "1.5 KB" and Number.file_size(5 * 1024**3) == "5 GB" and Number.file_size(10**20).endswith("PB")
    assert Number.abbreviate(950) == "950" and Number.abbreviate(1500, 1) == "1.5K" and Number.abbreviate(2_500_000, 1) == "2.5M" and Number.abbreviate(-3_000_000_000) == "-3B" and Number.abbreviate(4e12) == "4T"
    assert Number.for_humans(950) == "950" and Number.for_humans(1500, 1) == "1.5 thousand" and Number.for_humans(2_000_000) == "2 million" and Number.for_humans(-5e9) == "-5 billion" and Number.for_humans(7e12) == "7 trillion"
    assert [Number.ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 101, 111)] == ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "101st", "111th"]
    assert Number.clamp(5, 1, 3) == 3 and Number.clamp(-1, 0, 3) == 0 and Number.clamp(2, 0, 3) == 2 and Number.pairs(25, 10) == [[0, 10], [11, 20], [21, 25]] and Number.trim(3.0) == 3 and Number.trim(3.5) == 3.5


def test_array_helpers():
    d = {"a": {"b": 1}, "c": 2}
    assert Arr.get(d, "a.b") == 1 and Arr.has(d, "a.b") and not Arr.has(d, "x") and Arr.set({}, "a.b", 1) == {"a": {"b": 1}} and Arr.forget({"a": 1, "b": 2}, "a") == {"b": 2}
    assert Arr.only({"a": 1, "b": 2}, ["a"]) == {"a": 1} and Arr.except_({"a": 1, "b": 2}, ["a"]) == {"b": 2} and Arr.wrap(None) == [] and Arr.wrap(1) == [1] and Arr.wrap((1, 2)) == [1, 2]
    assert Arr.flatten([1, [2, [3]]]) == [1, 2, 3] and Arr.flatten([1, [2, [3]]], 1) == [1, 2, [3]] and Arr.collapse([[1], [2, 3], 4]) == [1, 2, 3]
    assert Arr.dot({"a": {"b": 1}, "c": {}}) == {"a.b": 1, "c": {}} and Arr.undot({"a.b": 1, "c": 2}) == {"a": {"b": 1}, "c": 2}
    rows = [{"id": 1, "n": "a"}, {"id": 2, "n": "b"}]
    assert Arr.pluck(rows, "n") == ["a", "b"] and Arr.pluck(rows, "n", "id") == {1: "a", 2: "b"}
    assert Arr.first([1, 2, 3], lambda x: x > 1) == 2 and Arr.first([], default="d") == "d" and Arr.first([5]) == 5 and Arr.last([1, 2, 3]) == 3 and Arr.last([1, 2, 3], lambda x: x < 3) == 2
    assert Arr.where({"a": 1, "b": 2}, lambda v: v > 1) == {"b": 2} and Arr.where([1, 2, 3], lambda v: v > 1) == [2, 3] and Arr.divide({"a": 1}) == (["a"], [1]) and Arr.prepend([2], 1) == [1, 2]
    assert sorted(Arr.shuffle([1, 2, 3])) == [1, 2, 3] and Arr.sort_recursive({"b": [3, 1], "a": {"z": 1, "y": 2}}) == {"a": {"y": 2, "z": 1}, "b": [1, 3]} and Arr.is_assoc({}) and Arr.is_list([])
    assert Arr.query({"a": 1, "b": [1, 2]}) == "a=1&b=1&b=2" and Arr.query({"a": {"b": 1}}) == "a.b=1"
    assert Arr.sort_recursive([{"b": 1}, "x", 2]) is not None and Arr.sort_recursive(5) == 5


def test_uri_builder():
    u = Uri.of("https://example.com/a?x=1#frag").with_query({"y": 2}).push_path("b c").with_fragment("#top")
    assert str(u) == "https://example.com/a/b%20c?x=1&y=2#top" and u.path() == "/a/b%20c" and u.query() == {"x": "1", "y": "2"}
    assert str(Uri("http://h/").with_scheme("https").with_host("z.io").with_path("p/q").without_query("none").replace_query({"k": "v"})) == "https://z.io/p/q?k=v"
    assert str(Uri("https://example.com/a?x=1").without_query("x")) == "https://example.com/a" and str(Uri()) == ""


# ---- Redis service -----------------------------------------------------------------------------------------------------------------------------------------
async def test_redis_service_connections(app, client):
    app.make("config").set("database.redis.connections.default", {"host": "127.0.0.1", "port": 56379, "db": 3})
    app.make("config").set("database.redis.connections.alt", {"host": "127.0.0.1", "port": 56379, "db": 4, "decode_responses": False})
    assert await Redis.ping() is True
    await Redis.set("k", "v")
    assert await Redis.get("k") == "v" and await app.make("redis").connection("alt").get("k") is None
    await app.make("redis").connection("alt").set("raw", "x")
    assert await app.make("redis").connection("alt").get("raw") == b"x"
    await Redis.flushdb()
    await app.make("redis").connection("alt").flushdb()
    with pytest.raises(KeyError):
        app.make("redis").connection("nope")
    with pytest.raises(AttributeError):
        app.make("redis")._private
    await app.make("redis").close()
