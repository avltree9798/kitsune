from kitsune.support import env

config = {
    "default": env("DB_CONNECTION", "sqlite"),
    "connections": {
        "sqlite": {"driver": "sqlite", "database": env("DB_DATABASE", "database/database.sqlite")},
        "mysql": {
            "driver": "mysql",
            "host": env("DB_HOST", "127.0.0.1"),
            "port": int(env("DB_PORT", 3306)),
            "database": env("DB_DATABASE", "kitsune"),
            "username": env("DB_USERNAME", "root"),
            "password": env("DB_PASSWORD", ""),
        },
        "pgsql": {
            "driver": "pgsql",
            "host": env("DB_HOST", "127.0.0.1"),
            "port": int(env("DB_PORT", 5432)),
            "database": env("DB_DATABASE", "kitsune"),
            "username": env("DB_USERNAME", "postgres"),
            "password": env("DB_PASSWORD", ""),
        },
    },
    "migrations": "database/migrations",
}
