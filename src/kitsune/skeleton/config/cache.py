from kitsune.support import env

config = {
    "default": env("CACHE_STORE", "file"),
    "prefix": env("CACHE_PREFIX", "kitsune"),
    "stores": {
        "file": {"driver": "file", "path": "storage/framework/cache"},
        "redis": {"driver": "redis", "host": env("REDIS_HOST", "127.0.0.1"), "port": int(env("REDIS_PORT", 6379)), "db": int(env("REDIS_CACHE_DB", 1))},
    },
}
