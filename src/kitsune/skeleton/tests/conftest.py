import os
import sys
from pathlib import Path

os.environ["APP_ENV"] = "testing"        # makes the framework load .env.testing
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest_asyncio  # noqa: E402
from kitsune.testing import make_client  # noqa: E402


@pytest_asyncio.fixture
async def app():
    from bootstrap.app import app

    return app


@pytest_asyncio.fixture
async def client(app):
    async with make_client(app) as c:      # migrates a fresh in-memory database for every test
        yield c
