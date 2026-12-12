"""Framework default configuration. Files in the app's ``config/`` directory are deep-merged over these."""

DEFAULTS: dict = {
    "app": {
        "name": "Kitsune",
        "env": "production",
        "debug": False,
        "url": "http://localhost:8000",
        "key": None,
        "timezone": "UTC",
        "locale": "en",
        "fallback_locale": "en",
        "available_locales": ["en"],
        "lang_path": "lang",
    },
    "database": {
        "default": "sqlite",
        "connections": {"sqlite": {"driver": "sqlite", "database": ":memory:"}},
        "migrations": "database/migrations",
    },
    "session": {
        "driver": "file",
        "lifetime": 120,
        "cookie": "kitsune_session",
        "path": "/",
        "domain": None,
        "secure": False,
        "http_only": True,
        "same_site": "lax",
        "files": "storage/framework/sessions",
    },
    "cache": {
        "default": "memory",
        "prefix": "kitsune",
        "stores": {
            "memory": {"driver": "memory"},
            "file": {"driver": "file", "path": "storage/framework/cache"},
            "database": {"driver": "database", "table": "cache"},
            "redis": {"driver": "redis", "host": "127.0.0.1", "port": 6379, "db": 0},
        },
    },
    "auth": {
        "defaults": {"guard": "web"},
        "guards": {"web": {"driver": "session", "provider": "users"}},
        "providers": {"users": {"driver": "model", "model": None}},
    },
    "logging": {
        "default": "stack",
        "channels": {
            "stack": {"driver": "stack", "channels": ["single"]},
            "single": {"driver": "single", "path": "storage/logs/kitsune.log", "level": "debug"},
            "stderr": {"driver": "stderr", "level": "debug"},
            "null": {"driver": "null"},
        },
    },
    "filesystems": {
        "default": "local",
        "disks": {
            "local": {"driver": "local", "root": "storage/app", "serve": True},
            "public": {"driver": "local", "root": "storage/app/public", "url": "/storage", "visibility": "public"},
        },
        "links": {"public/storage": "storage/app/public"},
    },
    "queue": {
        "default": "sync",
        "connections": {
            "sync": {"driver": "sync"},
            "memory": {"driver": "memory", "queue": "default"},
            "database": {"driver": "database", "table": "jobs", "queue": "default", "retry_after": 90},
            "redis": {"driver": "redis", "host": "127.0.0.1", "port": 6379, "queue": "default", "retry_after": 90, "prefix": "queues:"},
        },
        "failed": {"driver": "database", "table": "failed_jobs"},
    },
    "mail": {
        "default": "log",
        "mailers": {
            "log": {"transport": "log"},
            "array": {"transport": "array"},
            "smtp": {"transport": "smtp", "host": "127.0.0.1", "port": 587, "username": None, "password": None, "encryption": "tls"},
            "failover": {"transport": "failover", "mailers": ["smtp", "log"]},
        },
        "from": {"address": "hello@example.com", "name": "Kitsune"},
    },
    "broadcasting": {
        "default": "null",
        "path": "/broadcasting/socket",
        "middleware": ["web"],
        "guards": [None],
        "allowed_origins": [],
        "connections": {"redis": {"host": "127.0.0.1", "port": 6379, "db": 0}},
    },
    "hashing": {"driver": "scrypt", "scrypt": {"n": 16384, "r": 8, "p": 1}},
    "view": {"paths": ["resources/views"]},
    "cors": {
        "paths": ["api/*"],
        "allowed_methods": ["*"],
        "allowed_origins": ["*"],
        "allowed_headers": ["*"],
        "exposed_headers": [],
        "max_age": 0,
        "supports_credentials": False,
    },
}
