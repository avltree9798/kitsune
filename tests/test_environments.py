"""Sail and Homestead: generated development environments are valid documents and scripts."""
import io
import stat
import subprocess

import pytest
import yaml

from kitsune.console.command import Output
from kitsune.console.commands.environments import SERVICES, compose_document, provision_script
from kitsune.foundation import Application


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "My App"
    root.mkdir()
    (root / ".env").write_text("APP_NAME=x\nDB_HOST=127.0.0.1\n")
    app = Application.configure(root).with_config({"session.driver": "array", "app.name": "My App"}).create()

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    run.root = root
    return run


async def test_sail_installs_compose_dockerfile_script_and_environment(project):
    code, out = await project("sail:install")
    root = project.root
    document = yaml.safe_load((root / "docker-compose.yml").read_text())
    assert code == 0 and set(document["services"]) == {"app", "mysql", "redis", "mailpit"} and document["services"]["app"]["depends_on"] == ["mysql", "redis", "mailpit"]
    assert document["services"]["app"]["image"] == "my-app-app" and set(document["volumes"]) == {"sail-mysql", "sail-redis"} and document["networks"] == {"sail": {"driver": "bridge"}}
    assert (root / "docker" / "app" / "Dockerfile").read_text().startswith("FROM python:3.12-slim")
    sail = root / "sail"
    assert sail.stat().st_mode & stat.S_IXUSR and subprocess.run(["bash", "-n", str(sail)]).returncode == 0
    env = (root / ".env").read_text()
    assert "DB_HOST=mysql" in env and "DB_CONNECTION=mysql" in env and "REDIS_HOST=redis" in env and "MAIL_HOST=mailpit" in env and env.count("DB_HOST=") == 1
    assert (await project("sail:install"))[0] == 1
    code, out = await project("sail:install", "--force", "--with=pgsql,meilisearch,typesense,minio,memcached,beanstalkd")
    document = yaml.safe_load((root / "docker-compose.yml").read_text())
    assert code == 0 and "mysql" not in document["services"] and "pgsql" in document["services"] and "DB_CONNECTION=pgsql" in (root / ".env").read_text()
    assert (await project("sail:install", "--force", "--with=nope"))[0] == 1
    assert (await project("sail:install", "--force", "--with=mysql,pgsql"))[0] == 1
    code, out = await project("sail:install", "--force", "--with=none")
    document = yaml.safe_load((root / "docker-compose.yml").read_text())
    assert code == 0 and "depends_on" not in document["services"]["app"] and "volumes" not in document and "no extra services" in out
    assert (await project("sail:install", "--force", "--with=memcached"))[0] == 0 and "volumes" not in yaml.safe_load((root / "docker-compose.yml").read_text())


def test_every_service_definition_is_complete():
    document = compose_document(list(SERVICES), "x")
    assert set(document["services"]) == {"app", *SERVICES}
    for name, definition in document["services"].items():
        assert "image" in definition or name == "app"
    assert yaml.safe_load(yaml.safe_dump(document)) == document


async def test_homestead_generates_a_vagrant_environment(project):
    code, out = await project("homestead:make", "--memory=4096", "--cpus=4", "--ip=192.168.56.20", "--features=postgresql,redis,memcached,meilisearch,mailpit,beanstalkd,node,mysql")
    root = project.root
    settings = yaml.safe_load((root / "Homestead.yaml").read_text())
    assert code == 0 and settings["ip"] == "192.168.56.20" and settings["memory"] == 4096 and settings["cpus"] == 4 and settings["sites"] == [{"map": "my-app.test", "to": "/home/vagrant/code", "port": 8000}]
    assert settings["databases"] == ["my_app"] and "postgresql" in {k for f in settings["features"] for k in f}
    vagrantfile = (root / "Vagrantfile").read_text()
    assert 'config.vm.hostname = "my-app"' in vagrantfile and "scripts/homestead.sh" in vagrantfile and "{name}" not in vagrantfile
    script = root / "scripts" / "homestead.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0 and "my-app.test" in script.read_text() and "createdb my_app" in script.read_text() and script.stat().st_mode & stat.S_IXUSR
    assert (root / "after.sh").is_file()
    assert (await project("homestead:make"))[0] == 1
    code, _ = await project("homestead:make", "--force", "--name=Blog Site", "--domain=blog.example", "--database=blogdb")
    assert code == 0 and "blog.example" in (root / "Homestead.yaml").read_text() and "blogdb" in (root / "scripts" / "homestead.sh").read_text() and "blog-site" in (root / "Vagrantfile").read_text()
    assert (await project("homestead:make", "--force", "--features=nope"))[0] == 1
    assert subprocess.run(["bash", "-n", "/dev/stdin"], input=provision_script("a.test", "db", ["mysql", "redis"]).encode()).returncode == 0
