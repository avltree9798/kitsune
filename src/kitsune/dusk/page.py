"""Page objects and components: the URL, the sanity check and the element shortcuts of one screen or widget, kept out of the tests that use them."""

from __future__ import annotations

from typing import Any


class Page:
    """``await browser.visit(LoginPage())``. Override ``url`` (required), ``assert_`` (what must be true once loaded) and ``elements`` (``{"@email": "#email"}``)."""

    def url(self) -> str:
        raise NotImplementedError

    def assert_(self, browser: Any) -> Any:
        return None

    def elements(self) -> dict[str, str]:
        return {}

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


class Component:
    """A widget used on several pages: ``await browser.within(DatePicker(), lambda picker: ...)`` scopes every selector to ``selector()``."""

    def selector(self) -> str:
        raise NotImplementedError

    def assert_(self, browser: Any) -> Any:
        return None

    def elements(self) -> dict[str, str]:
        return {}
