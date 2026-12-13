"""Vite: tags and URLs for assets built by Vite. In development a ``public/hot`` file names the dev server and every entry point is served (with hot reload) from it; in production
the build's ``manifest.json`` maps each entry point to its hashed file, the chunks it imports and its styles.

Templates use ``{{ vite(["resources/css/app.css", "resources/js/app.js"]) }}``, ``{{ vite_asset("resources/images/logo.png") }}`` and ``{{ vite_react_refresh() }}``.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from pathlib import Path
from typing import Any, Callable

from markupsafe import Markup

from kitsune.foundation.provider import ServiceProvider

CSS = re.compile(r"\.(css|less|sass|scss|styl|stylus|pcss|postcss)(\?[^.]*)?$")
Attributes = dict[str, Any] | Callable[[str, str, dict[str, Any] | None, dict[str, Any] | None], dict[str, Any]]


class ViteManifestNotFound(RuntimeError):
    pass


class ViteEntryNotFound(RuntimeError):
    pass


class Vite:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.build_directory = "build"
        self.hot_file: str | None = None
        self.manifest_filename = "manifest.json"
        self.entry_points: list[str] = []
        self.nonce: str | None = None
        self.integrity_key: str | bool = "integrity"
        self.script_attributes: list[Attributes] = []
        self.style_attributes: list[Attributes] = []
        self.preload_attributes: list[Attributes] = []
        self.prefetch_strategy: tuple[int | None, str] | None = None
        self._manifests: dict[str, dict[str, Any]] = {}

    # -- configuration (all chainable) -----------------------------------------------------------------------------------------------------------------
    def use_build_directory(self, path: str) -> "Vite":
        self.build_directory = path.strip("/")
        return self

    def use_hot_file(self, path: str) -> "Vite":
        self.hot_file = path
        return self

    def use_manifest_filename(self, name: str) -> "Vite":
        self.manifest_filename = name
        return self

    def with_entry_points(self, entries: list[str]) -> "Vite":
        self.entry_points = list(entries)
        return self

    def use_csp_nonce(self, nonce: str | None = None) -> str:
        """Add ``nonce="..."`` to every tag (a random one when none is given) and return it, for your ``Content-Security-Policy`` header."""
        import secrets

        self.nonce = nonce or secrets.token_urlsafe(24)
        return self.nonce

    def use_integrity_key(self, key: str | bool) -> "Vite":
        self.integrity_key = key
        return self

    def use_script_tag_attributes(self, attributes: Attributes) -> "Vite":
        self.script_attributes.append(attributes)
        return self

    def use_style_tag_attributes(self, attributes: Attributes) -> "Vite":
        self.style_attributes.append(attributes)
        return self

    def use_preload_tag_attributes(self, attributes: Attributes) -> "Vite":
        self.preload_attributes.append(attributes)
        return self

    def prefetch(self, concurrency: int | None = None, event: str = "load") -> "Vite":
        """After ``event`` (default: the window's ``load``), fetch the dynamic imports of the page's entry points so later navigations feel instant."""
        self.prefetch_strategy = (concurrency, event)
        return self

    # -- locations --------------------------------------------------------------------------------------------------------------------------------
    def _public(self, *parts: str) -> Path:
        return Path(self.app.base_path("public", *parts))

    def _hot_path(self) -> Path:
        return Path(self.hot_file) if self.hot_file else self._public("hot")

    def is_running_hot(self) -> bool:
        return self._hot_path().is_file()

    def is_ready(self) -> bool:
        """True when there is either a dev server or a build: the layout can ask before asking for tags."""
        return self.is_running_hot() or self._manifest_path() is not None

    def _hot_url(self) -> str:
        return self._hot_path().read_text().strip().rstrip("/")

    def _manifest_path(self, build_directory: str | None = None) -> Path | None:
        directory = (build_directory or self.build_directory).strip("/")
        for candidate in (self._public(directory, self.manifest_filename), self._public(directory, ".vite", self.manifest_filename)):
            if candidate.is_file():
                return candidate
        return None

    def manifest(self, build_directory: str | None = None) -> dict[str, Any]:
        directory = (build_directory or self.build_directory).strip("/")
        path = self._manifest_path(directory)
        if path is None:
            raise ViteManifestNotFound(f"Vite manifest not found at: {self._public(directory, self.manifest_filename)}")
        key = f"{path}:{path.stat().st_mtime_ns}"
        if key not in self._manifests:
            self._manifests = {key: json.loads(path.read_text())}
        return self._manifests[key]

    def manifest_hash(self, build_directory: str | None = None) -> str | None:
        """A fingerprint of the build (``None`` while running hot or before a build): useful for cache-busting or Inertia-style asset versions."""
        if self.is_running_hot():
            return None
        path = self._manifest_path(build_directory)
        return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest() if path else None

    def _url(self, file: str, build_directory: str) -> str:
        return self.app.make("url").asset(f"{build_directory.strip('/')}/{file}")

    @staticmethod
    def _css_chunk(manifest: dict[str, Any], file: str) -> tuple[str, dict[str, Any] | None]:
        """A stylesheet a chunk imports is described by whichever manifest entry has that file (if any), not by the chunk that pulls it in."""
        return next(((name, chunk) for name, chunk in manifest.items() if chunk.get("file") == file), (file, None))

    def _chunk(self, manifest: dict[str, Any], entry: str) -> dict[str, Any]:
        if entry not in manifest:
            raise ViteEntryNotFound(f"Unable to locate file in Vite manifest: {entry}.")
        return manifest[entry]

    def asset(self, path: str, build_directory: str | None = None) -> str:
        if self.is_running_hot():
            return f"{self._hot_url()}/{path.lstrip('/')}"
        directory = build_directory or self.build_directory
        return self._url(self._chunk(self.manifest(directory), path)["file"], directory)

    def content(self, path: str, build_directory: str | None = None) -> str:
        """The built file itself (to inline a stylesheet or SVG)."""
        directory = build_directory or self.build_directory
        file = self._public(directory, self._chunk(self.manifest(directory), path)["file"])
        if not file.is_file():
            raise ViteManifestNotFound(f"Unable to locate Vite asset at: {file}")
        return file.read_text()

    # -- tags ---------------------------------------------------------------------------------------------------------------------------------------
    def _attributes(self, base: dict[str, Any], extra: list[Attributes], src: str, url: str, chunk: dict[str, Any] | None, manifest: dict[str, Any] | None) -> str:
        merged = dict(base)
        if self.integrity_key and chunk and self.integrity_key in chunk:
            merged["integrity"] = chunk[self.integrity_key]
        for source in extra:
            merged.update(source(src, url, chunk, manifest) if callable(source) else source)
        if self.nonce:
            merged["nonce"] = self.nonce
        return " ".join(html.escape(k) if v is True else f'{html.escape(k)}="{html.escape(str(v), quote=True)}"' for k, v in merged.items() if v not in (False, None))

    def _script(self, src: str, url: str, chunk: dict[str, Any] | None = None, manifest: dict[str, Any] | None = None) -> str:
        return f"<script {self._attributes({'type': 'module', 'src': url}, self.script_attributes, src, url, chunk, manifest)}></script>"

    def _style(self, src: str, url: str, chunk: dict[str, Any] | None = None, manifest: dict[str, Any] | None = None) -> str:
        return f"<link {self._attributes({'rel': 'stylesheet', 'href': url}, self.style_attributes, src, url, chunk, manifest)} />"

    def _preload(self, src: str, url: str, chunk: dict[str, Any] | None, manifest: dict[str, Any] | None) -> str:
        base = {"rel": "preload", "as": "style", "href": url} if CSS.search(url) else {"rel": "modulepreload", "as": "script", "href": url}
        return f"<link {self._attributes(base, self.preload_attributes, src, url, chunk, manifest)} />"

    def __call__(self, entries: str | list[str] | None = None, build_directory: str | None = None) -> Markup:
        names = [entries] if isinstance(entries, str) else list(entries if entries is not None else self.entry_points)
        if self.is_running_hot():
            hot = self._hot_url()
            tags = [self._script("@vite/client", f"{hot}/@vite/client")]
            for entry in names:
                url = f"{hot}/{entry.lstrip('/')}"
                tags.append(self._style(entry, url) if CSS.search(entry) else self._script(entry, url))
            return Markup("".join(tags))
        directory = build_directory or self.build_directory
        manifest = self.manifest(directory)
        preloads: dict[str, str] = {}
        styles: dict[str, str] = {}
        scripts: list[str] = []
        seen: set[str] = set()

        def imported(entry: str) -> None:
            chunk = self._chunk(manifest, entry)
            for name in chunk.get("imports", []):
                if name in seen:
                    continue
                seen.add(name)
                child = self._chunk(manifest, name)
                url = self._url(child["file"], directory)
                preloads.setdefault(url, self._preload(name, url, child, manifest))
                for css in child.get("css", []):
                    css_url, (css_src, css_chunk) = self._url(css, directory), self._css_chunk(manifest, css)
                    preloads.setdefault(css_url, self._preload(css_src, css_url, css_chunk, manifest))
                    styles.setdefault(css_url, self._style(css_src, css_url, css_chunk, manifest))
                imported(name)

        for entry in names:
            chunk = self._chunk(manifest, entry)
            url = self._url(chunk["file"], directory)
            preloads.setdefault(url, self._preload(entry, url, chunk, manifest))
            imported(entry)
            for css in chunk.get("css", []):
                css_url, (css_src, css_chunk) = self._url(css, directory), self._css_chunk(manifest, css)
                preloads.setdefault(css_url, self._preload(css_src, css_url, css_chunk, manifest))
                styles.setdefault(css_url, self._style(css_src, css_url, css_chunk, manifest))
            if CSS.search(chunk["file"]):
                styles.setdefault(url, self._style(entry, url, chunk, manifest))
            else:
                scripts.append(self._script(entry, url, chunk, manifest))
        markup = "".join(preloads.values()) + "".join(styles.values()) + "".join(scripts)
        if self.prefetch_strategy is not None:
            markup += self._prefetch(manifest, names, directory)
        return Markup(markup)

    def _prefetch(self, manifest: dict[str, Any], entries: list[str], directory: str) -> str:
        """Script that, once the page has loaded, adds ``<link rel=prefetch>`` for every dynamically imported chunk (``concurrency`` at a time)."""
        urls: list[str] = []
        pending, visited = list(entries), set(entries)
        while pending:
            chunk = manifest.get(pending.pop(0), {})
            for name in [*chunk.get("imports", []), *chunk.get("dynamicImports", [])]:
                if name not in visited and name in manifest:
                    visited.add(name)
                    pending.append(name)
                    if name in chunk.get("dynamicImports", []):
                        urls.append(self._url(manifest[name]["file"], directory))
                        urls.extend(self._url(css, directory) for css in manifest[name].get("css", []))
        if not urls:
            return ""
        concurrency, event = self.prefetch_strategy or (None, "load")
        nonce = f' nonce="{html.escape(self.nonce)}"' if self.nonce else ""
        script = (
            "(function () {const urls = " + json.dumps(urls).replace("</", "<\\/") + f"; const limit = {concurrency if concurrency else 'urls.length'}; let started = 0;"
            " const next = () => { if (started >= urls.length) { return; } const url = urls[started++]; const link = document.createElement('link');"
            " link.rel = 'prefetch'; link.href = url; link.onload = link.onerror = next; document.head.appendChild(link); };"
            f" window.addEventListener({json.dumps(event)}, () => setTimeout(() => {{ for (let i = 0; i < limit; i++) {{ next(); }} }}, 0)); }})();"
        )
        return f"<script{nonce}>{script}</script>"

    def react_refresh(self) -> Markup:
        """The preamble React's fast refresh needs in development (nothing in production)."""
        if not self.is_running_hot():
            return Markup("")
        hot = self._hot_url()
        nonce = f' nonce="{html.escape(self.nonce)}"' if self.nonce else ""
        return Markup(f'<script type="module"{nonce}>import RefreshRuntime from "{html.escape(hot)}/@react-refresh"; RefreshRuntime.injectIntoGlobalHook(window); '
                      "window.$RefreshReg$ = () => {}; window.$RefreshSig$ = () => (type) => type; window.__vite_plugin_react_preamble_installed__ = true;</script>")


class ViteProxy:
    """What templates see as ``vite``: the container's Vite, looked up when used (views are built before every service is)."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def __call__(self, *args: Any, **kwargs: Any) -> Markup:
        return self._app.make("vite")(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._app.make("vite"), name)


class ViteServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("vite", lambda c: Vite(c))
        self.app.alias("vite", Vite)


__all__ = ["Vite", "ViteEntryNotFound", "ViteManifestNotFound", "ViteProxy", "ViteServiceProvider"]
