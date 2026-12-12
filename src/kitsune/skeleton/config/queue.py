from kitsune.support import env

config = {
    "default": env("QUEUE_CONNECTION", "sync"),         # "sync" runs jobs immediately; use "database" or "redis" with `shokunin queue:work`
    "connections": {
        "redis": {"driver": "redis", "host": env("REDIS_HOST", "127.0.0.1"), "port": int(env("REDIS_PORT", 6379))},
    },
}
