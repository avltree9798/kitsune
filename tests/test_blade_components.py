"""Blade components: anonymous and class-based, slots, attribute bags, @props and @aware, dynamic components."""
import pytest

from kitsune.view.blade.errors import BladeSyntaxError
from kitsune.view.blade.runtime import AttributeBag, Slot, class_names
from test_blade import views  # noqa: F401  (the fixture)


def test_anonymous_components_with_props_slots_and_attributes(views):
    views.write("components.alert", "@props({'type': 'info', 'dismissible': False})<div {{ attributes.merge({'class': 'alert alert-' + type}) }}>{{ slot }}@if(dismissible)[x]@endif</div>")
    assert views.run("<x-alert>Careful</x-alert>") == '<div class="alert alert-info">Careful</div>'
    assert views.run('<x-alert type="error" class="mt-4" id="a1" dismissible>Boom</x-alert>') == '<div class="alert alert-error mt-4" id="a1">Boom[x]</div>'
    assert views.run('<x-alert :type="kind" :dismissible="False" data-x="1"/>', kind="warn") == '<div class="alert alert-warn" data-x="1"></div>'
    assert views.run('<x-alert ::type="x">z</x-alert>') == '<div class="alert alert-info" :type="x">z</div>'.replace(' :type="x"', ' :type="x"')
    views.write("components.plain", "<p {{ attributes }}>{{ slot }}</p>")
    assert views.run('<x-plain id="a" title="t &amp; u">hi <b>{{ who }}</b></x-plain>', who="<w>") == '<p id="a" title="t &amp;amp; u">hi <b>&lt;w&gt;</b></p>'
    assert views.run("<x-plain required/>") == "<p required></p>"
    views.write("components.card.index", "<card>{{ slot }}</card>")
    views.write("components.forms.field", "<f>{{ slot }}</f>")
    views.write("components.deep.deep", "<d/>")
    assert views.run("<x-card>a</x-card><x-forms.field>b</x-forms.field><x-deep/>") == "<card>a</card><f>b</f><d/>"
    with pytest.raises(Exception, match="x-nowhere"):
        views.run("<x-nowhere/>")


def test_named_slots_and_slot_attributes(views):
    views.write("components.modal", "<m>@isset(title)<h>{{ title }}|{{ title.attributes.get('class') }}</h>@endisset{{ slot }}<f>{{ footer if footer else 'no footer' }}</f>"
                                   "{{ 'filled' if slot.has_actual_content() else 'empty' }}</m>")
    assert views.run('<x-modal><x-slot:title class="big">Hi {{ n }}</x-slot>Body<x-slot name="footer">Bye</x-slot></x-modal>', n=1) == "<m><h>Hi 1|big</h>Body<f>Bye</f>filled</m>"
    assert views.run("<x-modal></x-modal>") == "<m><f>no footer</f>empty</m>"
    assert views.run("<x-modal><!-- c --> </x-modal>").endswith("empty</m>")
    views.write("components.shell", "<s>{{ page_title }}-{{ slot }}</s>")
    assert views.run("<x-shell><x-slot:page-title>T</x-slot>x</x-shell>") == "<s>T-x</s>"


def test_loops_and_nesting_inside_components(views):
    views.write("components.list", "<ul>{{ slot }}</ul>")
    views.write("components.row", "@props(['n'])<li>{{ n }}</li>")
    assert views.run("<x-list>@foreach(items as item)<x-row :n=\"item\"/>@endforeach</x-list>", items=[1, 2]) == "<ul><li>1</li><li>2</li></ul>"
    views.write("components.outer", "@props({'theme': 'light'})<o>{{ slot }}</o>")
    views.write("components.inner", "@aware({'theme': 'light'})@props({'x': 1})<i class=\"{{ theme }}\">{{ x }}</i>")
    assert views.run('<x-outer theme="dark"><x-inner/></x-outer>') == '<o><i class="dark">1</i></o>'
    assert views.run("<x-outer><x-inner/></x-outer>") == '<o><i class="light">1</i></o>'
    views.write("components.aware_default", "@aware({'theme': 'fallback'})@props([])<i>{{ theme }}</i>")
    assert views.run("<x-aware-default/>") == "<i>fallback</i>"


def test_class_components_by_registration_and_by_convention(app, views):
    class Badge:
        def __init__(self, text, colour="red"):
            self.text, self.colour = text, colour
            self._private = "hidden"

        def shout(self):
            return self.text.upper()

        def data(self):
            return {"extra": "!"}

        def render(self):
            return "components.badge_view"

    views.write("components.badge_view", "<b {{ attributes }}>{{ shout() }}{{ extra }} {{ colour }} {{ slot }}</b>")
    app.make("view").blade.component("badge", Badge)
    assert views.run('<x-badge text="new" data-id="3">!!</x-badge>') == '<b data-id="3">NEW! red !!</b>'
    assert views.run('<x-badge :text="t" colour="blue"/>', t="a") == "<b >A! blue </b>"
    assert views.run('<x-user-card name="ada lovelace" role="admin" class="wide">+</x-user-card>') == '<div class="card wide">AL ada lovelace (admin)+</div>'
    assert views.run('<x-user-card name="grace hopper"/>') == '<div class="card">GH grace hopper (member)</div>'
    assert views.run('<x-forms.input label="Name"/>') == "<label>Name<input type='text'></label>"
    assert views.run('<x-forms.input label="Pw" type="password"/>') == "<label>Pw<input type='password'></label>"
    app.make("view").blade.component("hidden", type("Hidden", (), {"should_render": lambda self: False}))
    assert views.run("<x-hidden/>") == ""
    app.make("view").blade.component("bare", type("Bare", (), {}))
    with pytest.raises(Exception, match="no render"):
        views.run("<x-bare/>")
    views.write("elsewhere.simple", "<s>{{ slot }}</s>")
    app.make("view").blade.component("alias", "elsewhere.simple")
    assert views.run("<x-alias>ok</x-alias>") == "<s>ok</s>"


def test_dynamic_components_and_namespaces(app, views, tmp_path):
    views.write("components.one", "<1>{{ slot }}</1>")
    views.write("components.two", "<2/>")
    assert views.run('<x-dynamic-component :component="which">body</x-dynamic-component>', which="one") == "<1>body</1>"
    assert views.run('<x-dynamic-component component="two"/>') == "<2/>"
    package = tmp_path / "pkgviews"
    (package / "components").mkdir(parents=True)
    (package / "components" / "note.blade.html").write_text("<n>{{ slot }}</n>")
    app.make("view").add_namespace("pkg", str(package))
    assert views.run("<x-pkg::note>hi</x-pkg::note>") == "<n>hi</n>"
    app.make("view").blade.component_namespace("ext", "app.view.components")
    assert views.run('<x-ext::user-card name="a b"/>').startswith('<div class="card">AB')


def test_component_tag_errors(views):
    views.write("components.c", "<c>{{ slot }}</c>")
    for source, fragment in (("<x-c>never closed", "never closed"), ("<x-c></x-d>", "does not match"), ("<x-c", "never closed by >"), ('<x-c a="b>x</x-c>', "never closed"),
                             ("<x-slot:t>x</x-slot>", "directly inside"), ("<x-c><x-slot/></x-c>", "needs a name"), ("<x-c><x-slot:t/></x-c>", "cannot be self-closing"),
                             ("<x-c :a/>", "needs a value"), ("<x-c :a=\"1 +\"/>", "Invalid Python"), ("</x-c>", "does not match"), ("<x-c =x/>", "cannot read")):
        with pytest.raises(BladeSyntaxError, match=fragment):
            views.run(source)
    assert views.run("a < b <x and x-y <xy") == "a < b <x and x-y <xy"
    assert views.run('<x- />') == "<x- />"
    assert views.run("<x-c a=b>z</x-c>") == "<c>z</c>"
    assert views.run("<x-c\n   a='1'\n>q</x-c>") == "<c>q</c>"


def test_the_attribute_bag_and_helpers():
    bag = AttributeBag({"class": "a", "id": "x", "data-n": 1, "disabled": True, "hidden": False, "none": None, "style": "color: red"})
    assert str(bag) == 'class="a" id="x" data-n="1" disabled style="color: red"' and bag.__html__() == str(bag)
    assert bag.get("id") == "x" and bag.get("zz", 9) == 9 and bag.has("id", "class") and not bag.has("id", "zz") and bag.has_any("zz", "id") and bag.missing("zz") and bag["id"] == "x"
    assert dict(bag.only("id", ["class"]).attributes) == {"id": "x", "class": "a"} and "id" not in bag.except_("id").attributes and "class" not in bag.except_(["class"]).attributes
    assert set(bag.where_starts_with("data-", "id").attributes) == {"id", "data-n"} and "data-n" not in bag.where_does_not_start_with("data-").attributes
    assert set(bag.filter(lambda v, k: k == "id").attributes) == {"id"}
    merged = bag.merge({"class": "base", "type": "text", "style": "margin: 0"})
    assert merged.get("class") == "base a" and merged.get("type") == "text" and merged.get("style") == "margin: 0;color: red" and merged.get("id") == "x"
    assert AttributeBag({"class": "c"}).class_("x", {"y": True, "z": False}).get("class") == "x y c"
    assert AttributeBag({"class": "c"}).prepends({"class": "p"}).get("class") == "p c"
    assert AttributeBag().is_empty() and not AttributeBag() and bag.is_not_empty() and bool(bag) and len(list(bag)) == 7
    assert class_names(["a", "", None, {"b": 1, "c": 0}, "a b"]) == "a b" and class_names("x y") == "x y"
    slot = Slot("<p>hi</p>", {"class": "k"})
    assert not slot.is_empty() and slot.has_actual_content() and slot.attributes.get("class") == "k" and Slot("").is_empty() and not Slot("<!-- only --> ").has_actual_content()
