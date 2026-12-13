"""Vite: development tags from the hot file, production tags from the manifest, and every knob in between."""
import json
import re

import pytest

from kitsune.facades import Vite as ViteFacade
from kitsune.vite import Vite, ViteEntryNotFound, ViteManifestNotFound

MANIFEST = {
    "resources/js/app.js": {"file": "assets/app-abc123.js", "src": "resources/js/app.js", "isEntry": True, "imports": ["_shared-def.js"], "dynamicImports": ["resources/js/chart.js"],
                            "css": ["assets/app-111.css"], "integrity": "sha384-app"},
    "resources/js/admin.js": {"file": "assets/admin-777.js", "src": "resources/js/admin.js", "isEntry": True, "imports": ["_shared-def.js"], "dynamicImports": ["resources/js/chart.js", "gone.js"]},
    "resources/css/app.css": {"file": "assets/app-222.css", "src": "resources/css/app.css", "isEntry": True},
    "resources/js/chart.js": {"file": "assets/chart-333.js", "src": "resources/js/chart.js", "isDynamicEntry": True, "css": ["assets/chart-444.css"]},
    "_shared-def.js": {"file": "assets/shared-def.js", "imports": ["_deep.js"], "css": ["assets/shared-555.css"]},
    "_deep.js": {"file": "assets/deep.js"},
    "resources/images/logo.png": {"file": "assets/logo-666.png", "src": "resources/images/logo.png"},
}


@pytest.fixture
def public(app, tmp_path):
    app.base_path_override = None
    root = tmp_path / "public"
    (root / "build").mkdir(parents=True)
    (root / "build" / "manifest.json").write_text(json.dumps(MANIFEST))
    (root / "build" / "assets").mkdir()
    (root / "build" / "assets" / "app-222.css").write_text("body{color:red}")
    vite = Vite(app)
    vite._public = lambda *parts: root.joinpath(*parts)
    vite.root = root
    return vite


def test_production_tags_follow_the_manifest(public):
    tags = public(["resources/css/app.css", "resources/js/app.js"])
    assert re.split(r"(?<=>)(?=<(?:link|script))", str(tags)) == [
        '<link rel="preload" as="style" href="/build/assets/app-222.css" />',
        '<link rel="modulepreload" as="script" href="/build/assets/app-abc123.js" integrity="sha384-app" />',
        '<link rel="modulepreload" as="script" href="/build/assets/shared-def.js" />',
        '<link rel="preload" as="style" href="/build/assets/shared-555.css" />',
        '<link rel="modulepreload" as="script" href="/build/assets/deep.js" />',
        '<link rel="preload" as="style" href="/build/assets/app-111.css" />',
        '<link rel="stylesheet" href="/build/assets/app-222.css" />',
        '<link rel="stylesheet" href="/build/assets/shared-555.css" />',
        '<link rel="stylesheet" href="/build/assets/app-111.css" />',
        '<script type="module" src="/build/assets/app-abc123.js" integrity="sha384-app"></script>',
    ]
    assert not public.is_running_hot() and public.is_ready()


def test_chunks_shared_by_several_entries_are_listed_once(public):
    tags = str(public(["resources/js/app.js", "resources/js/admin.js"]))
    assert tags.count("shared-def.js") == 1 and tags.count("deep.js") == 1 and tags.count("admin-777.js") == 2 and tags.count('<script type="module"') == 2
    public.prefetch()
    script = str(public(["resources/js/app.js", "resources/js/admin.js"]))
    assert script.count("chart-333.js") == 1                                                              # two entries import it dynamically: prefetched once, never preloaded


def test_development_tags_come_from_the_dev_server(public):
    (public.root / "hot").write_text("http://localhost:5173/\n")
    assert public.is_running_hot() and public.manifest_hash() is None
    assert str(public(["resources/css/app.css", "resources/js/app.js"])) == (
        '<script type="module" src="http://localhost:5173/@vite/client"></script>'
        '<link rel="stylesheet" href="http://localhost:5173/resources/css/app.css" />'
        '<script type="module" src="http://localhost:5173/resources/js/app.js"></script>')
    assert public.asset("resources/images/logo.png") == "http://localhost:5173/resources/images/logo.png"
    assert "@react-refresh" in public.react_refresh() and "localhost:5173" in public.react_refresh()
    other = public.use_hot_file(str(public.root / "elsewhere"))
    assert other is public and not public.is_running_hot()
    assert public.use_hot_file(str(public.root / "hot")).use_build_directory("/build/").with_entry_points(["resources/js/app.js"])(
        ).count("resources/js/app.js") == 1


def test_assets_content_and_the_manifest(public):
    assert public.asset("resources/images/logo.png") == "/build/assets/logo-666.png"
    assert public.content("resources/css/app.css") == "body{color:red}"
    assert public.manifest_hash() and public.manifest_hash() == public.manifest_hash()
    assert public.react_refresh() == ""
    first = public.manifest()
    assert public.manifest() is first                                                                    # cached while the file is unchanged
    (public.root / "build" / "manifest.json").write_text(json.dumps({"x": {"file": "x.js"}}))
    assert "x" in public.manifest()
    with pytest.raises(ViteEntryNotFound, match="resources/js/missing.js"):
        public("resources/js/missing.js")
    with pytest.raises(ViteEntryNotFound):
        public.asset("nope")
    (public.root / "build" / "manifest.json").write_text(json.dumps(MANIFEST))
    with pytest.raises(ViteManifestNotFound, match="Unable to locate Vite asset"):
        public.content("resources/js/app.js")                                                            # in the manifest, but the file was never built
    with pytest.raises(ViteManifestNotFound, match="Vite manifest not found"):
        public(["resources/js/app.js"], "other-build")
    assert not Vite(public.app).is_ready()                                                               # the application's own public/ has neither a build nor a hot file


def test_vite_5_keeps_the_manifest_in_a_dot_vite_folder(public):
    (public.root / "build" / ".vite").mkdir()
    (public.root / "build" / "manifest.json").rename(public.root / "build" / ".vite" / "manifest.json")
    assert public.is_ready() and "app-abc123" in public("resources/js/app.js")
    public.use_manifest_filename("custom.json")
    assert not public.is_ready() and public.manifest_hash() is None
    with pytest.raises(ViteManifestNotFound):
        public("resources/js/app.js")


def test_attributes_nonce_and_integrity(public):
    public.use_script_tag_attributes({"defer": True, "data-turbo-track": "reload", "async": False, "skip": None})
    public.use_style_tag_attributes(lambda src, url, chunk, manifest: {"media": "screen", "data-src": src})
    public.use_preload_tag_attributes({"crossorigin": "anonymous"})
    nonce = public.use_csp_nonce()
    assert len(nonce) >= 24 and public.use_csp_nonce("fixed") == "fixed"
    tags = str(public(["resources/js/app.js", "resources/css/app.css"]))
    assert '<script type="module" src="/build/assets/app-abc123.js" integrity="sha384-app" defer data-turbo-track="reload" nonce="fixed"></script>' in tags
    assert 'async' not in tags and 'skip' not in tags
    assert '<link rel="stylesheet" href="/build/assets/app-222.css" media="screen" data-src="resources/css/app.css" nonce="fixed" />' in tags and 'crossorigin="anonymous"' in tags
    assert tags.count('nonce="fixed"') == tags.count("<script") + tags.count("<link")
    public.use_integrity_key(False)
    assert "integrity" not in public("resources/js/app.js")
    public.use_integrity_key("integrity")
    assert 'integrity="sha384-app"' in public("resources/js/app.js")
    public.nonce = None
    public.use_integrity_key("other-key")
    assert "integrity" not in public("resources/js/app.js")
    public.use_script_tag_attributes({"data-x": 'a"b<'})
    assert 'data-x="a&quot;b&lt;"' in public("resources/js/app.js")                                    # values are escaped


def test_prefetch_loads_dynamic_chunks_after_the_page(public):
    plain = str(public("resources/js/app.js"))
    assert "prefetch" not in plain
    public.prefetch(2, "load")
    tags = str(public("resources/js/app.js"))
    script = tags[tags.index("<script>"):]
    assert "/build/assets/chart-333.js" in script and "/build/assets/chart-444.css" in script and "window.addEventListener(\"load\"" in script and "const limit = 2" in script
    public.prefetch(None, "DOMContentLoaded")
    public.use_csp_nonce("n0nce")
    script = str(public("resources/js/app.js"))
    assert 'const limit = urls.length' in script and '"DOMContentLoaded"' in script and '<script nonce="n0nce">(function' in script
    assert "prefetch" not in str(public("resources/css/app.css")) and "chart" not in str(public("resources/css/app.css"))      # no dynamic imports, nothing to prefetch


def test_templates_use_the_helpers(app, tmp_path):
    root = tmp_path / "public"
    (root / "build").mkdir(parents=True)
    (root / "build" / "manifest.json").write_text(json.dumps(MANIFEST))
    (root / "build" / "assets").mkdir()
    (root / "build" / "assets" / "app-222.css").write_text("body{}")
    vite = app.make("vite")
    vite._public = lambda *parts: root.joinpath(*parts)
    env = app.make("view").env
    out = env.from_string("{{ vite(['resources/css/app.css']) }}|{{ vite_asset('resources/images/logo.png') }}|{{ vite_content('resources/css/app.css') }}|{{ vite_react_refresh() }}|"
                          "{% if vite.is_ready() %}ready{% endif %}").render()
    assert out == '<link rel="preload" as="style" href="/build/assets/app-222.css" /><link rel="stylesheet" href="/build/assets/app-222.css" />|/build/assets/logo-666.png|body{}||ready'
    assert ViteFacade.asset("resources/images/logo.png") == "/build/assets/logo-666.png"
    (root / "hot").write_text("http://localhost:5173")
    assert "@vite/client" in env.from_string("{{ vite(['resources/js/app.js'], 'whatever') }}").render()


def test_the_skeleton_ships_the_vite_setup():
    import kitsune
    from pathlib import Path

    skeleton = Path(kitsune.__file__).parent / "skeleton"
    package = json.loads((skeleton / "package.json").read_text())
    assert package["scripts"] == {"dev": "vite", "build": "vite build"} and "vite" in package["devDependencies"]
    assert "kitsune.js" in (skeleton / "vite.config.js").read_text() and (skeleton / "vite.kitsune.js").is_file()
    assert (skeleton / "resources" / "js" / "app.js").is_file() and (skeleton / "resources" / "css" / "app.css").is_file()
    assert "vite.is_ready()" in (skeleton / "resources" / "views" / "layouts" / "app.html").read_text()
    assert "public/hot" in (skeleton / ".gitignore").read_text() and "node_modules/" in (skeleton / ".gitignore").read_text()
