"""View objects, shared data, composers, template globals and request-bound data."""
import pytest

from kitsune.http.context import reset_current_request, set_current_request
from kitsune.http.request import Request
from kitsune.session.store import ArrayHandler, Store
from kitsune.view.factory import View, view


def in_request(app, session=True):
    request = Request(Request.create("/x").scope | {"app": app})
    if session:
        request.set_session(Store("s", ArrayHandler(120)))
    return request, set_current_request(request)


def write(app, name, body):
    from pathlib import Path

    path = Path(app.resource_path("views", *name.split("/")))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def test_view_objects_render_and_become_responses(app):
    path = write(app, "unit_probe.html", "Hello {{ who }}|{{ shared_value }}|{{ errors.first('x') }}")
    try:
        views = app.make("view")
        views.share("shared_value", "S")
        views.share({"other": "O"})
        v = views.make("unit_probe", {"who": "A"}, 201).with_("extra", 1).with_({"more": 2})
        assert isinstance(v, View) and v.data == {"who": "A", "extra": 1, "more": 2} and v.status == 201
        assert v.render() == "Hello A|S|" and str(v) == "Hello A|S|" and v.to_response().status_code == 201 and v.to_response(None).body == b"Hello A|S|"
        assert views.exists("unit_probe") and not views.exists("nope.nothing")
        with pytest.raises(FileNotFoundError, match="View \\[nope\\] not found"):
            views.render("nope", {})
        assert view("unit_probe", {"who": "B"}).render().startswith("Hello B") and view("unit_probe").status == 200
    finally:
        path.unlink()


def test_composers_match_names_by_pattern(app):
    path = write(app, "unit_comp.html", "{{ tag }}")
    try:
        views = app.make("view")
        views.composer("unit_*", lambda v: v.with_("tag", "composed"))
        views.composer("other*", lambda v: v.with_("tag", "wrong"))
        assert views.make("unit_comp").render() == "composed"
    finally:
        path.unlink()


def test_request_data_exposes_errors_and_helpers(app):
    path = write(app, "unit_helpers.html", "{{ errors.first('email') }}|{{ csrf_field() }}|{{ method_field('put') }}|{{ old('name', 'dflt') }}|{{ session('k', 'sd') }}|{{ app_name }}|{{ auth_user() }}")
    try:
        views = app.make("view")
        assert views.make("unit_helpers").render().split("|")[:1] == [""]
        out = views.make("unit_helpers").render()
        assert 'name="_token" value=""' in out and 'name="_method" value="PUT"' in out and "|dflt|sd|" in out and out.endswith("|None")
        request, token = in_request(app)
        try:
            request.session.regenerate_token()
            request.session.put("errors", {"default": {"email": ["Bad email."]}})
            request.session.put("k", "kv")
            request.session.put("_old_input", {"name": "Old"})
            out = views.make("unit_helpers").render()
            assert out.startswith("Bad email.|") and request.session.token() in out and "|Old|kv|" in out
            request.session.put("errors", "garbage")
            assert views.make("unit_helpers").render().startswith("|")
            request2, token2 = in_request(app, session=False)
            assert views.make("unit_helpers").render().startswith("|") and "|sd|" in views.make("unit_helpers").render()
            reset_current_request(token2)
        finally:
            reset_current_request(token)
    finally:
        path.unlink()


def test_template_globals_for_urls_config_and_translation(app):
    from kitsune.facades import Route

    Route.get("/u/{id}", lambda id: id).name("unit.show")
    path = write(app, "unit_globals.html", "{{ route('unit.show', id=3) }}|{{ route('unit.show', {'id': 4}) }}|{{ url('a/b') }}|{{ asset('x.css') }}|{{ config('app.name') }}|{{ config() is not none }}|{{ __('missing.key') }}|{{ trans('missing.key') }}|{{ trans_choice('missing.key', 2) }}")
    try:
        out = app.make("view").make("unit_globals").render().split("|")
        assert out[0].endswith("/u/3") and out[1].endswith("/u/4") and out[2].endswith("/a/b") and out[3].endswith("/x.css") and out[5] == "True" and out[6] == "missing.key"
    finally:
        path.unlink()


def test_template_lookup_tries_each_extension_and_text_is_not_escaped(app):
    paths = [write(app, "unit_ext.txt", "<b>{{ v }}</b>"), write(app, "unit_html.html", "<b>{{ v }}</b>")]
    try:
        views = app.make("view")
        assert views.make("unit_ext", {"v": "<i>"}).render() == "<b><i></b>" and views.make("unit_html", {"v": "<i>"}).render() == "<b>&lt;i&gt;</b>"
        assert views.exists("unit_ext") and not views.exists("unit_ext.sub")
    finally:
        for p in paths:
            p.unlink()
