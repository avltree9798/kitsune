from kitsune.support import env

# The suite runs against SQLite by default; set KITSUNE_TEST_DB=mysql|pgsql to run it against a real server.
config = {
    "default": env("KITSUNE_TEST_DB", "sqlite"),
    "connections": {
        "sqlite": {"driver": "sqlite", "database": ":memory:"},
        "file": {"driver": "sqlite", "database": env("KITSUNE_TEST_SQLITE_FILE", ":memory:")},      # a file-backed database that outlives the application (for the test-helper tests)
        "mysql": {"driver": "mysql", "host": "127.0.0.1", "port": int(env("KITSUNE_MYSQL_PORT", 33306)),
                  "database": "kitsune_test", "username": "root", "password": "secret"},
        "pgsql": {"driver": "pgsql", "host": "127.0.0.1", "port": int(env("KITSUNE_PGSQL_PORT", 55432)),
                  "database": "kitsune_test", "username": "postgres", "password": "secret"},
    },
}
