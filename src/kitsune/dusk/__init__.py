"""Dusk: browser tests against the real application. ``DuskServer`` serves the app, ``BrowserManager`` drives Chromium through Playwright, ``Browser`` is the fluent API
(``visit``, ``type``, ``press``, ``wait_for``, ``assert_see``, ``login_as``...), and ``Page`` / ``Component`` keep selectors out of the tests.

Install the extra (``pip install kitsune-framework[dusk]``), run ``shokunin dusk:install`` and ``shokunin dusk:browsers``, then ``shokunin dusk``. Register
``kitsune.dusk.DuskServiceProvider`` in local and testing environments only.
"""

from kitsune.dusk.browser import Browser
from kitsune.dusk.manager import BrowserManager, DuskServer
from kitsune.dusk.page import Component, Page
from kitsune.dusk.provider import DuskServiceProvider

__all__ = ["Browser", "BrowserManager", "Component", "DuskServer", "DuskServiceProvider", "Page"]
