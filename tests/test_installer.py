"""`kitsune new` end to end: scaffold, run the generated app's commands and its own test suite."""
import os
import subprocess
import sys

import pytest

from kitsune.console.installer import create_project, main


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    return create_project("my-blog", tmp_path_factory.mktemp("proj"))


def run(project, *args, env_extra=None):
    env = {**os.environ, **(env_extra or {})}
    env.pop("APP_ENV", None)
    return subprocess.run([sys.executable, "shokunin", *args], cwd=project, capture_output=True, text=True, env=env, timeout=120)


def test_scaffold_has_the_laravel_shaped_layout_and_a_generated_key(project):
    for path in ("bootstrap/app.py", "config/app.py", "app/models/user.py", "routes/web.py", "routes/api.py",
                 "database/migrations", "resources/views/welcome.html", "storage/logs", "tests/test_example.py", "shokunin", ".env"):
        assert (project / path).exists(), path
    env = (project / ".env").read_text()
    assert "APP_NAME=My Blog" in env and "APP_KEY=base64:" in env
    assert os.access(project / "shokunin", os.X_OK)
    assert "__APP_NAME__" not in "".join(p.read_text() for p in project.rglob("*.md"))


def test_installer_rejects_unsafe_names_and_non_empty_targets(tmp_path):
    for bad in ("../evil", "a/b", "", ".hidden", "-x", "a" * 80):
        with pytest.raises(ValueError):
            create_project(bad, tmp_path)
    create_project("ok", tmp_path)
    with pytest.raises(ValueError, match="not empty"):
        create_project("ok", tmp_path)
    assert main(["new", "../x"]) == 1 and main([]) == 1


def test_shokunin_list_about_and_route_list(project):
    out = run(project, "list")
    assert out.returncode == 0, out.stderr
    for name in ("migrate", "make:model", "route:list", "serve", "proverb"):
        assert name in out.stdout
    assert "My Blog" in run(project, "about").stdout
    routes = run(project, "route:list").stdout
    assert "/up" in routes and "/api/ping" in routes


def test_migrate_seed_and_status(project):
    out = run(project, "migrate", "--seed")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "create_users_table" in out.stdout and "seeding completed" in out.stdout.lower()
    assert "Yes" in run(project, "migrate:status").stdout


def test_make_commands_generate_importable_code(project):
    for args in (["make:model", "Post", "--all"], ["make:controller", "Admin/ReportController", "--invokable"],
                 ["make:request", "StorePostRequest"], ["make:middleware", "EnsureAdmin"], ["make:policy", "PostPolicy"],
                 ["make:command", "SendReport"], ["make:test", "Orders"], ["make:migration", "add_slug_to_posts_table"]):
        out = run(project, *args)
        assert out.returncode == 0, f"{args}: {out.stdout}{out.stderr}"
    compiled = subprocess.run([sys.executable, "-m", "compileall", "-q", "app", "database", "tests"], cwd=project, capture_output=True, text=True)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    assert (project / "app/models/post.py").exists() and (project / "app/http/controllers/admin/report_controller.py").exists()
    assert any(p.name.endswith("_create_posts_table.py") for p in (project / "database/migrations").iterdir())


def test_make_refuses_path_traversal_and_overwrites(project):
    bad = run(project, "make:controller", "../../evil")
    assert bad.returncode != 0 and not (project.parent / "evil.py").exists()
    again = run(project, "make:request", "StorePostRequest")
    assert again.returncode != 0 and "already exists" in again.stdout


def test_the_generated_applications_own_test_suite_passes(project):
    env = {**os.environ}
    env.pop("APP_ENV", None)
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_example.py"],
                         cwd=project, capture_output=True, text=True, env=env, timeout=180)
    assert out.returncode == 0, out.stdout + out.stderr
    assert " passed" in out.stdout and "failed" not in out.stdout


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_shokunin_serve_answers_real_http_requests(project):
    import time
    import urllib.error
    import urllib.request

    run(project, "migrate")
    port = _free_port()
    env = {**os.environ}
    env.pop("APP_ENV", None)
    server = subprocess.Popen([sys.executable, "shokunin", "serve", "--port", str(port)], cwd=project, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/up", timeout=1)
                break
            except (urllib.error.URLError, ConnectionError, OSError):
                if server.poll() is not None:
                    pytest.fail("server exited early:\n" + (server.stdout.read() if server.stdout else ""))
                time.sleep(0.25)
        else:
            pytest.fail("server did not start")

        home = urllib.request.urlopen(base + "/", timeout=5)
        body = home.read().decode()
        assert home.status == 200 and "Your Kitsune application is running" in body
        assert any(k.lower() == "set-cookie" for k, _ in home.getheaders())          # the web group starts a session

        ping = urllib.request.urlopen(base + "/api/ping", timeout=5)
        assert ping.status == 200 and ping.read() == b'{"pong":true}'

        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(base + "/definitely-not-here", timeout=5)
        assert missing.value.code == 404

        req = urllib.request.Request(base + "/api/ping", data=b"{}", method="POST", headers={"Accept": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as wrong:
            urllib.request.urlopen(req, timeout=5)
        assert wrong.value.code == 405 and "GET" in wrong.value.headers["Allow"]
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
