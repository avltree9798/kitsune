import sys
from pathlib import Path

import pytest_asyncio

FIXTURE = Path(__file__).parent / "fixture_app"
sys.path.insert(0, str(FIXTURE))
sys.path.insert(0, str(Path(__file__).parent))

from kitsune.testing import make_client  # noqa: E402


@pytest_asyncio.fixture
async def app():
    import importlib.util

    spec = importlib.util.spec_from_file_location("fixture_bootstrap", FIXTURE / "bootstrap" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


@pytest_asyncio.fixture
async def client(app):
    async with make_client(app) as c:
        yield c
