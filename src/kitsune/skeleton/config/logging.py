from kitsune.support import env

config = {
    "default": env("LOG_CHANNEL", "stack"),
    "channels": {
        "stack": {"driver": "stack", "channels": ["single"]},
        "single": {"driver": "single", "path": "storage/logs/kitsune.log", "level": "debug"},
        "null": {"driver": "null"},
    },
}
