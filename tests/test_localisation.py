"""Translation lookup, replacements, pluralisation, per-request locale isolation, negotiation and localised validation."""
import asyncio
import json

import pytest

from kitsune import helpers
from kitsune.facades import Lang
from kitsune.localisation import Translator, plural_index
from kitsune.validation import Validator


@pytest.fixture
def lang(app):
    return app.make("translator")


def test_lookup_group_keys_flat_keys_fallback_and_missing(lang):
    assert lang.get("Welcome", locale="es") == "Bienvenido"                                # flat JSON: the English text is the key
    assert lang.get("messages.greeting.title", locale="es") == "Saludos"                    # group file, nested key
    assert lang.get("messages.only_en", locale="es") == "Only in English"                   # falls back to the fallback locale
    assert lang.get("messages.only_en", locale="es", fallback=False) == "messages.only_en"  # ...unless told not to
    assert lang.get("Never translated") == "Never translated" and lang.get("no.such.key") == "no.such.key"
    assert lang.has("Welcome", "es") and not lang.has("Welcome", "es", fallback=False) is False and lang.has("messages.only_en", "es")
    assert not lang.has("nope", "es") and Lang.get("Welcome", locale="es") == "Bienvenido" and lang.trans("Welcome", locale="es") == "Bienvenido"


def test_replacements_support_case_variants_and_longest_name_first(lang):
    assert lang.get("Hello, :name!", {"name": "Ana"}, "es") == "¡Hola, Ana!"
    assert lang.get("messages.greeting.body", {"name": "ana", "code": "x7"}, "es") == "Hola ana, tu código es X7 (Ana)"
    assert lang.get(":a and :ab", {"a": "1", "ab": "2"}) == "1 and 2"                         # `ab` is replaced before `a`
    assert lang.get("no placeholders", {"x": 1}) == "no placeholders" and lang.get("n=:n", {"n": 5}) == "n=5"


@pytest.mark.parametrize("n,expected", [(0, "No hay manzanas"), (1, "Hay una manzana"), (2, "Hay 2 manzanas"), (50, "Hay 50 manzanas")])
def test_choice_with_explicit_counts_and_ranges(lang, n, expected):
    assert lang.choice("messages.apples", n, locale="es") == expected


def test_choice_in_other_languages_and_with_lists(lang):
    assert lang.choice("messages.apples", [1, 2, 3], locale="en") == "3 apples" and lang.choice("messages.apples", 1, locale="en") == "One apple"
    assert lang.choice("messages.apples", 7, locale="ja") == "りんごが7個" and lang.choice("messages.apples", 0, locale="ja") == "りんごなし"
    assert [lang.choice("messages.apples", n, locale="ru") for n in (0, 1, 2, 5, 11, 21, 22, 25)] == [
        "нет яблок", "1 яблоко", "2 яблока", "5 яблок", "11 яблок", "21 яблоко", "22 яблока", "25 яблок"]
    assert lang.choice("one|many", 1, locale="en") == "one" and lang.choice("one|many", 5, locale="en") == "many"
    assert lang.choice("{1} single|[3,5] a few|lots", 4, locale="en") == "a few" and lang.choice("{1} single|[3,5] a few|lots", 9, locale="en") == "lots"
    assert lang.choice("[0,1] few|[2,*] many", 100) == "many" and lang.choice("{1.5} one and a half|other", 1.5) == "one and a half"
    assert lang.select("{9} only explicit", 1, "en") == "only explicit"                       # no match and no plain form: last segment
    assert lang.choice("items: :count (:n)", 2, {"n": "x"}) == "items: 2 (x)"


@pytest.mark.parametrize("locale,n,idx", [
    ("en", 1, 0), ("en", 2, 1), ("de", 0, 1), ("ja", 5, 0), ("zh_CN", 5, 0), ("fr", 0, 0), ("fr", 1, 0), ("fr", 2, 1), ("pt_BR", 1, 0), ("pt-br", 5, 1),
    ("ru", 1, 0), ("ru", 21, 0), ("ru", 3, 1), ("ru", 11, 2), ("ru", 12, 2), ("ru", 100, 2), ("pl", 1, 0), ("pl", 3, 1), ("pl", 12, 2), ("pl", 22, 1),
    ("cs", 1, 0), ("cs", 3, 1), ("cs", 5, 2), ("ar", 0, 0), ("ar", 1, 1), ("ar", 2, 2), ("ar", 5, 3), ("ar", 15, 4), ("ar", 100, 5), ("en", -1, 0),
])
def test_plural_rules_by_language(locale, n, idx):
    assert plural_index(locale, n) == idx


async def test_locale_is_per_task_and_never_leaks_between_concurrent_requests(app, lang):
    seen = {}
    gate = asyncio.Event()

    async def request(name, locale):
        lang.set_locale(locale)
        await gate.wait()                                   # both tasks have set their locale before either reads it
        await asyncio.sleep(0)
        seen[name] = lang.locale()

    t1, t2 = asyncio.ensure_future(request("a", "es")), asyncio.ensure_future(request("b", "ja"))
    await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(t1, t2)
    assert seen == {"a": "es", "b": "ja"} and lang.locale() == "en"                               # the test task itself is unaffected
    with lang.with_locale("es"):
        assert lang.is_locale("es") and helpers.trans("Welcome") == "Bienvenido"
        with lang.with_locale("ja"):
            assert lang.locale() == "ja"
        assert lang.locale() == "es"
    assert lang.locale() == "en"


@pytest.mark.parametrize("bad", ["../../etc/passwd", "es/../..", "", "e", "x" * 40, "es;rm", "../es"])
def test_hostile_locale_names_are_rejected_and_never_touch_the_filesystem(lang, bad):
    with pytest.raises(ValueError, match="Invalid locale"):
        lang.set_locale(bad)
    with pytest.raises(ValueError):
        with lang.with_locale(bad):
            pass
    assert lang.get("Welcome", locale=bad) == "Welcome" and lang._messages(bad) == {}


def test_negotiation_honours_q_values_and_language_only_matches(lang):
    avail = ["en", "es", "ja", "pt-BR"]
    n = lambda header: lang.negotiate(header, avail)                                               # noqa: E731
    assert n("es-MX,es;q=0.9,en;q=0.8") == "es" and n("ja;q=0.5, en;q=0.9") == "en" and n("pt-BR") == "pt-BR" and n("pt_br") == "pt-BR"
    assert n("fr, de;q=0.8") is None and n("") is None and n(None) is None and n("x" * 600) is None
    assert n("en;q=abc, es;q=0.4") == "es"                                                          # a malformed q-value is skipped, not fatal


async def test_locale_middleware_uses_accept_language_then_session_and_sets_content_language(client):
    r = await client.get_json("/lang", headers={"Accept-Language": "es-ES,es;q=0.9"})
    r.assert_ok().assert_json({"locale": "es", "welcome": "Bienvenido", "apples": "Hay 3 manzanas", "only_en": "Only in English"})
    assert r.headers["content-language"] == "es"
    (await client.get_json("/lang", headers={"Accept-Language": "ja"})).assert_json({"locale": "ja", "apples": "りんごが3個"})
    (await client.get_json("/lang", headers={"Accept-Language": "fr"})).assert_json({"locale": "en", "welcome": "Welcome"})     # unsupported: default
    (await client.get_json("/lang")).assert_json({"locale": "en"})
    assert (await client.get_json("/lang", headers={"Accept-Language": "ru"})).json("apples") == "3 яблока"


async def test_locale_stored_in_the_session_wins_over_the_browser_header(app, client):
    from kitsune.facades import Route

    Route.get("/set-locale", lambda request: request.session.put("locale", "ja") or {"ok": 1}).middleware("web")
    await client.get_json("/set-locale")
    (await client.get_json("/lang", headers={"Accept-Language": "es"})).assert_json({"locale": "ja"})
    assert (await client.session()).get("locale") == "ja"


async def test_validation_messages_and_attributes_are_translated_with_english_fallback(app, client):
    app.make("translator").set_locale("es")
    v = Validator({"name": "", "email": "nope", "title": ""}, {"name": "required|min:3", "email": "email", "title": "required", "age": "numeric|min:5"}, app=app)
    assert not await v.passes()
    assert v.errors().first("name") == "El campo nombre es obligatorio."
    assert v.errors().first("email") == "El campo correo electrónico debe ser un correo válido."
    assert v.errors().first("title") == "Necesitamos un título."                                      # validation.custom.<attr>.<rule>
    sized = Validator({"name": "ab", "n": 3}, {"name": "min:3", "n": "numeric|min:5"}, app=app)
    await sized.passes()
    assert sized.errors().first("name") == "El campo nombre debe tener al menos 3 caracteres." and sized.errors().first("n") == "El valor de n debe ser al menos 5."
    gap = Validator({"x": "abc"}, {"x": "integer"}, app=app)
    await gap.passes()
    assert gap.errors().first("x") == "The x field must be an integer."                                # no Spanish string: English default
    explicit = Validator({"name": ""}, {"name": "required"}, messages={"name.required": "Custom wins"}, app=app)
    await explicit.passes()
    assert explicit.errors().first("name") == "Custom wins"


async def test_jinja_helpers_and_namespaces(app, client, tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "es.json").write_text(json.dumps({"hi": "hola paquete"}))
    (tmp_path / "pkg" / "es").mkdir()
    (tmp_path / "pkg" / "es" / "ui.json").write_text(json.dumps({"title": "Título"}))
    lang = app.make("translator")
    lang.add_namespace("blog", str(tmp_path / "pkg"))
    assert lang.get("blog::hi", locale="es") == "hola paquete" and lang.get("blog::ui.title", locale="es") == "Título"
    with lang.with_locale("es"):
        views = app.make("view")
        rendered = views.env.from_string("{{ __('Welcome') }} / {{ trans('Hello, :name!', {'name': 'Zed'}) }} / {{ trans_choice('messages.apples', 0) }}").render()
        assert rendered == "Bienvenido / ¡Hola, Zed! / No hay manzanas"
        assert helpers.__("Welcome") == "Bienvenido" and helpers.trans_choice("messages.apples", 1) == "Hay una manzana"
    lang.flush()
    assert lang.get("blog::hi", locale="es") == "hola paquete"


async def test_the_middleware_restores_the_locale_when_the_request_ends(app, client):
    await client.get_json("/lang", headers={"Accept-Language": "ja"})
    assert app.make("translator").locale() == "en"                                                   # nothing leaked into this context
