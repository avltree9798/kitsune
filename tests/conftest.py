import os
import sys
from pathlib import Path

import pytest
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


@pytest.fixture(autouse=True)
def isolated_environment():
    """Loading a project's .env in-process writes to os.environ, and `serve` edits sys.path and the working directory: none of it may leak."""
    environ, path, cwd = dict(os.environ), list(sys.path), os.getcwd()
    yield
    os.environ.clear()
    os.environ.update(environ)
    sys.path[:] = path
    os.chdir(cwd)


@pytest.fixture(scope="session")
def aws():
    """A local AWS (S3, SQS, SES, DynamoDB) served by moto: real HTTP, real XML/JSON wire formats, no account needed."""
    import socket

    from moto.server import ThreadedMotoServer

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = ThreadedMotoServer(port=port, verbose=False)
    server.start()
    yield {"endpoint": f"http://127.0.0.1:{port}", "key": "test-key", "secret": "test-secret", "region": "us-east-1"}
    server.stop()


@pytest.fixture(scope="session")
def sftp_server(tmp_path_factory):
    """A real SFTP server (asyncssh) chrooted to a temporary directory, with a known host key."""
    import asyncio
    import threading

    import asyncssh

    root = tmp_path_factory.mktemp("sftp-root")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    fingerprint = host_key.convert_to_public().get_fingerprint("sha256")
    ready = threading.Event()
    state: dict = {}

    client_key = asyncssh.generate_private_key("ssh-ed25519")
    client_fingerprint = client_key.convert_to_public().get_fingerprint("sha256")

    class Server(asyncssh.SSHServer):
        def password_auth_supported(self):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == "kitsune" and key.get_fingerprint("sha256") == client_fingerprint

        def validate_password(self, username, password):
            return (username, password) == ("kitsune", "secret")

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        server = loop.run_until_complete(asyncssh.listen("127.0.0.1", 0, server_factory=Server, server_host_keys=[host_key],
                                                         sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(root))))
        state.update(port=server.sockets[0].getsockname()[1], loop=loop, server=server)
        ready.set()
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(10)
    yield {"host": "127.0.0.1", "port": state["port"], "username": "kitsune", "password": "secret", "host_fingerprint": fingerprint, "root_dir": str(root),
           "client_key_pem": client_key.export_private_key().decode(), "host_public_key": host_key.convert_to_public().export_public_key("openssh").decode()}
    state["loop"].call_soon_threadsafe(state["server"].close)
    state["loop"].call_soon_threadsafe(state["loop"].stop)
