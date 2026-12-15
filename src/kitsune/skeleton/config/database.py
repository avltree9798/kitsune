from kitsune.support import env

config = {
    "default": env("DB_CONNECTION", "sqlite"),
    "connections": {
        "sqlite": {"driver": "sqlite", "database": env("DB_DATABASE", "database/database.sqlite")},
        # A Hoshiko shared database: the [databases.DB] binding in worker.toml (`hoshiko dev` / `hoshiko deploy`).
        "hoshiko": {"driver": "hoshiko", "binding": env("DB_BINDING", "DB")},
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
    # Hoshiko applies these SQL files on activation; `python shokunin hoshiko:migrations` writes them.
    "hoshiko_migrations": "database/hoshiko",
}
