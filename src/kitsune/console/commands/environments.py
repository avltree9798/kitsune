"""``sail:install`` (Docker) and ``homestead:make`` (Vagrant): development environments for a Kitsune application."""

from __future__ import annotations

import re
import stat
from pathlib import Path
from typing import Any

from kitsune.console.command import Command

SERVICES: dict[str, dict[str, Any]] = {
    "mysql": {"image": "mysql:8.4", "ports": ["${FORWARD_DB_PORT:-3306}:3306"], "environment": {"MYSQL_ROOT_PASSWORD": "${DB_PASSWORD:-secret}", "MYSQL_DATABASE": "${DB_DATABASE:-kitsune}"},
              "volumes": ["sail-mysql:/var/lib/mysql"], "healthcheck": {"test": ["CMD", "mysqladmin", "ping", "-p${DB_PASSWORD:-secret}"], "retries": 3, "timeout": "5s"}},
    "pgsql": {"image": "postgres:16", "ports": ["${FORWARD_DB_PORT:-5432}:5432"], "environment": {"POSTGRES_DB": "${DB_DATABASE:-kitsune}", "POSTGRES_USER": "${DB_USERNAME:-postgres}",
                                                                                                    "POSTGRES_PASSWORD": "${DB_PASSWORD:-secret}"},
              "volumes": ["sail-pgsql:/var/lib/postgresql/data"], "healthcheck": {"test": ["CMD", "pg_isready", "-q", "-d", "${DB_DATABASE:-kitsune}", "-U", "${DB_USERNAME:-postgres}"], "retries": 3, "timeout": "5s"}},
    "redis": {"image": "redis:7-alpine", "ports": ["${FORWARD_REDIS_PORT:-6379}:6379"], "volumes": ["sail-redis:/data"], "healthcheck": {"test": ["CMD", "redis-cli", "ping"], "retries": 3, "timeout": "5s"}},
    "memcached": {"image": "memcached:1.6-alpine", "ports": ["${FORWARD_MEMCACHED_PORT:-11211}:11211"]},
    "meilisearch": {"image": "getmeili/meilisearch:latest", "ports": ["${FORWARD_MEILISEARCH_PORT:-7700}:7700"], "environment": {"MEILI_NO_ANALYTICS": "${MEILISEARCH_NO_ANALYTICS:-false}"},
                    "volumes": ["sail-meilisearch:/meili_data"], "healthcheck": {"test": ["CMD", "wget", "--no-verbose", "--spider", "http://127.0.0.1:7700/health"], "retries": 3, "timeout": "5s"}},
    "typesense": {"image": "typesense/typesense:27.1", "ports": ["${FORWARD_TYPESENSE_PORT:-8108}:8108"], "environment": {"TYPESENSE_DATA_DIR": "/typesense-data",
                                                                                                                           "TYPESENSE_API_KEY": "${TYPESENSE_API_KEY:-xyz}"}, "volumes": ["sail-typesense:/typesense-data"]},
    "mailpit": {"image": "axllent/mailpit:latest", "ports": ["${FORWARD_MAILPIT_PORT:-1025}:1025", "${FORWARD_MAILPIT_DASHBOARD_PORT:-8025}:8025"]},
    "minio": {"image": "minio/minio:latest", "ports": ["${FORWARD_MINIO_PORT:-9000}:9000", "${FORWARD_MINIO_CONSOLE_PORT:-8900}:8900"],
              "environment": {"MINIO_ROOT_USER": "sail", "MINIO_ROOT_PASSWORD": "password"}, "volumes": ["sail-minio:/data"], "command": 'minio server /data --console-address ":8900"'},
    "beanstalkd": {"image": "schickling/beanstalkd", "ports": ["${FORWARD_BEANSTALKD_PORT:-11300}:11300"]},
}
DEFAULT_SERVICES = ["mysql", "redis", "mailpit"]
ENVIRONMENT = {"mysql": {"DB_CONNECTION": "mysql", "DB_HOST": "mysql", "DB_PORT": "3306", "DB_USERNAME": "root", "DB_PASSWORD": "secret"},
               "pgsql": {"DB_CONNECTION": "pgsql", "DB_HOST": "pgsql", "DB_PORT": "5432", "DB_USERNAME": "postgres", "DB_PASSWORD": "secret"},
               "redis": {"REDIS_HOST": "redis"}, "memcached": {"MEMCACHED_HOST": "memcached"}, "meilisearch": {"MEILISEARCH_HOST": "http://meilisearch:7700"},
               "typesense": {"TYPESENSE_HOST": "typesense"}, "mailpit": {"MAIL_HOST": "mailpit", "MAIL_PORT": "1025"}, "minio": {"AWS_ENDPOINT": "http://minio:9000"},
               "beanstalkd": {"BEANSTALKD_HOST": "beanstalkd"}}

DOCKERFILE = """FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /var/www/html

RUN apt-get update && apt-get install -y --no-install-recommends git curl default-mysql-client postgresql-client redis-tools && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

EXPOSE 8000
CMD ["python", "shokunin", "serve", "--host", "0.0.0.0", "--port", "8000"]
"""

SAIL = r"""#!/usr/bin/env bash
# Kitsune Sail: a thin wrapper around docker compose for this application's containers.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
COMPOSE=(docker compose)
SERVICE="${APP_SERVICE:-app}"

exec_app() { "${COMPOSE[@]}" exec -T "$SERVICE" "$@"; }
exec_tty() { "${COMPOSE[@]}" exec "$SERVICE" "$@"; }

if [ $# -eq 0 ]; then
    set -- ps
fi

case "$1" in
    up|down|stop|start|restart|ps|logs|build|pull|top)
        "${COMPOSE[@]}" "$@" ;;
    shokunin|artisan)
        shift; exec_tty python shokunin "$@" ;;
    test)
        shift; exec_tty python shokunin test -- "$@" ;;
    python|pip|pytest)
        exec_tty "$@" ;;
    shell|bash)
        exec_tty bash ;;
    root-shell)
        "${COMPOSE[@]}" exec -u root "$SERVICE" bash ;;
    tinker)
        exec_tty python shokunin tinker ;;
    mysql)
        "${COMPOSE[@]}" exec mysql bash -c 'MYSQL_PWD=${MYSQL_ROOT_PASSWORD} mysql -u root ${MYSQL_DATABASE}' ;;
    psql)
        "${COMPOSE[@]}" exec pgsql bash -c 'PGPASSWORD=${POSTGRES_PASSWORD} psql -U ${POSTGRES_USER} ${POSTGRES_DB}' ;;
    redis)
        "${COMPOSE[@]}" exec redis redis-cli ;;
    *)
        "${COMPOSE[@]}" "$@" ;;
esac
"""


def compose_document(services: list[str], app_name: str) -> dict[str, Any]:
    app: dict[str, Any] = {"build": {"context": "./docker/app"}, "image": f"{re.sub(r'[^a-z0-9-]', '-', app_name.lower())}-app", "working_dir": "/var/www/html",
                           "ports": ["${APP_PORT:-8000}:8000"], "environment": {"APP_ENV": "local", "APP_DEBUG": "true"}, "volumes": [".:/var/www/html"], "networks": ["sail"]}
    if services:
        app["depends_on"] = services
    document: dict[str, Any] = {"services": {"app": app}, "networks": {"sail": {"driver": "bridge"}}}
    volumes: dict[str, Any] = {}
    for name in services:
        definition = dict(SERVICES[name])
        definition["networks"] = ["sail"]
        for volume in definition.get("volumes", []):
            volumes[volume.split(":", 1)[0]] = None
        document["services"][name] = definition
    if volumes:
        document["volumes"] = {k: {"driver": "local"} for k in volumes}
    return document


class SailInstall(Command):
    signature = "sail:install {--with= : Comma-separated services (or none): " + ", ".join(SERVICES) + "} {--force : Overwrite existing files}"
    description = "Add a Docker development environment (docker-compose.yml and the ./sail script)"
    boots_services = False

    async def handle(self) -> int:
        import yaml

        requested = [s.strip() for s in (self.option("with") or ",".join(DEFAULT_SERVICES)).split(",") if s.strip() and s.strip() != "none"]
        unknown = [s for s in requested if s not in SERVICES]
        if unknown:
            self.error(f"Unknown service(s): {', '.join(unknown)}. Choose from: {', '.join(SERVICES)}.")
            return 1
        if "mysql" in requested and "pgsql" in requested:
            self.error("Choose either mysql or pgsql as the database service, not both.")
            return 1
        root = Path(self.app.base_path())
        compose, dockerfile, sail = root / "docker-compose.yml", root / "docker" / "app" / "Dockerfile", root / "sail"
        for path in (compose, dockerfile, sail):
            if path.exists() and not self.option("force"):
                self.error(f"{path.relative_to(root)} already exists; use --force to replace it.")
                return 1
        dockerfile.parent.mkdir(parents=True, exist_ok=True)
        compose.write_text(yaml.safe_dump(compose_document(requested, str(self.app.make("config").get("app.name", "kitsune"))), sort_keys=False))
        dockerfile.write_text(DOCKERFILE)
        sail.write_text(SAIL)
        sail.chmod(sail.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self._environment(root, requested)
        self.info(f"Sail installed with: {', '.join(requested) or 'no extra services'}. Start it with ./sail up -d")
        return 0

    def _environment(self, root: Path, services: list[str]) -> None:
        wanted: dict[str, str] = {}
        for name in services:
            wanted.update(ENVIRONMENT.get(name, {}))
        for filename in (".env", ".env.example"):
            file = root / filename
            if not file.is_file():
                continue
            text = file.read_text()
            for key, value in wanted.items():
                if re.search(rf"^{key}=", text, re.M):
                    text = re.sub(rf"^{key}=.*$", f"{key}={value}", text, flags=re.M)
                else:
                    text = text.rstrip("\n") + f"\n{key}={value}\n"
            file.write_text(text)


HOMESTEAD_YAML = """ip: "{ip}"
memory: {memory}
cpus: {cpus}
provider: virtualbox

authorize: ~/.ssh/id_ed25519.pub
keys:
    - ~/.ssh/id_ed25519

folders:
    - map: .
      to: /home/vagrant/code

sites:
    - map: {domain}
      to: /home/vagrant/code
      port: 8000

databases:
    - {database}

features:
{features}
"""

VAGRANTFILE = """# Generated by `shokunin homestead:make`. The settings live in Homestead.yaml.
require "yaml"

settings = YAML.load_file(File.join(File.dirname(__FILE__), "Homestead.yaml"))

Vagrant.configure("2") do |config|
  config.vm.box = "bento/ubuntu-24.04"
  config.vm.hostname = "{name}"
  config.vm.network "private_network", ip: settings["ip"]

  config.vm.provider "virtualbox" do |vb|
    vb.name = "{name}"
    vb.memory = settings["memory"]
    vb.cpus = settings["cpus"]
  end

  settings["folders"].each do |folder|
    config.vm.synced_folder File.expand_path(folder["map"]), folder["to"]
  end

  settings["sites"].each do |site|
    config.vm.network "forwarded_port", guest: 80, host: 8080, auto_correct: true
  end

  config.vm.provision "shell", path: "./scripts/homestead.sh", privileged: true
  config.vm.provision "shell", path: "./after.sh", privileged: false
end
"""

FEATURE_SCRIPTS = {
    "mysql": "apt-get install -y mysql-server\nmysql -e \"CREATE DATABASE IF NOT EXISTS `{database}`;\"",
    "postgresql": "apt-get install -y postgresql\nsudo -u postgres createdb {database} || true",
    "redis": "apt-get install -y redis-server\nsystemctl enable --now redis-server",
    "memcached": "apt-get install -y memcached\nsystemctl enable --now memcached",
    "meilisearch": "curl -fsSL https://install.meilisearch.com | sh\nmv meilisearch /usr/local/bin/",
    "mailpit": "bash < <(curl -sL https://raw.githubusercontent.com/axllent/mailpit/develop/install.sh)",
    "beanstalkd": "apt-get install -y beanstalkd\nsystemctl enable --now beanstalkd",
    "node": "curl -fsSL https://deb.nodesource.com/setup_20.x | bash -\napt-get install -y nodejs",
}
DEFAULT_FEATURES = ["mysql", "redis", "node"]


def provision_script(domain: str, database: str, features: list[str]) -> str:
    parts = ["#!/usr/bin/env bash", "set -euo pipefail", "export DEBIAN_FRONTEND=noninteractive", "apt-get update", "apt-get install -y software-properties-common curl git build-essential nginx",
             "apt-get install -y python3 python3-venv python3-pip"]
    parts += [FEATURE_SCRIPTS[f].format(database=database) for f in features]
    parts.append(f"""cat > /etc/nginx/sites-available/{domain} <<'NGINX'
server {{
    listen 80;
    server_name {domain};
    location / {{
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }}
}}
NGINX
ln -sf /etc/nginx/sites-available/{domain} /etc/nginx/sites-enabled/{domain}
rm -f /etc/nginx/sites-enabled/default
systemctl reload nginx""")
    parts.append("""cat > /etc/systemd/system/kitsune.service <<'UNIT'
[Unit]
Description=Kitsune application
After=network.target

[Service]
User=vagrant
WorkingDirectory=/home/vagrant/code
ExecStart=/home/vagrant/code/.venv/bin/python shokunin serve --host 127.0.0.1 --port 8000
Restart=on-failure

[Install]
WantedBy=multi-user.target
UNIT
sudo -u vagrant python3 -m venv /home/vagrant/code/.venv
sudo -u vagrant /home/vagrant/code/.venv/bin/pip install -r /home/vagrant/code/requirements.txt
systemctl daemon-reload
systemctl enable --now kitsune""")
    return "\n".join(parts) + "\n"


class HomesteadMake(Command):
    signature = ("homestead:make {--name= : The VM name} {--ip=192.168.56.10 : The private network address} {--memory=2048} {--cpus=2} {--domain= : The site's host name} "
                 "{--database= : The database to create} {--features= : Comma-separated: " + ", ".join(FEATURE_SCRIPTS) + "} {--force : Overwrite existing files}")
    description = "Generate a Vagrant development VM (Homestead.yaml, Vagrantfile and its provisioning script)"
    boots_services = False

    async def handle(self) -> int:
        root = Path(self.app.base_path())
        name = re.sub(r"[^a-z0-9-]", "-", str(self.option("name") or root.name).lower()).strip("-") or "kitsune"
        domain, database = self.option("domain") or f"{name}.test", self.option("database") or name.replace("-", "_")
        features = [f.strip() for f in (self.option("features") or ",".join(DEFAULT_FEATURES)).split(",") if f.strip()]
        unknown = [f for f in features if f not in FEATURE_SCRIPTS]
        if unknown:
            self.error(f"Unknown feature(s): {', '.join(unknown)}. Choose from: {', '.join(FEATURE_SCRIPTS)}.")
            return 1
        targets = {"Homestead.yaml": HOMESTEAD_YAML.format(ip=self.option("ip"), memory=int(self.option("memory")), cpus=int(self.option("cpus")), domain=domain, database=database,
                                                            features="\n".join(f"    - {f}: true" for f in features)),
                   "Vagrantfile": VAGRANTFILE.replace("{name}", name), "scripts/homestead.sh": provision_script(domain, database, features),
                   "after.sh": "#!/usr/bin/env bash\n# Runs after provisioning, as the vagrant user. Put your own setup here.\n"}
        for relative in targets:
            if (root / relative).exists() and not self.option("force"):
                self.error(f"{relative} already exists; use --force to replace it.")
                return 1
        for relative, content in targets.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            if relative.endswith(".sh"):
                path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.info(f"Homestead files created for [{domain}]. Run `vagrant up`, and add `{self.option('ip')} {domain}` to your hosts file.")
        return 0
