from kitsune.support import env

config = {
    "default": env("FILESYSTEM_DISK", "local"),
    "disks": {
        "local": {"driver": "local", "root": "storage/app", "serve": True},
        "public": {"driver": "local", "root": "storage/app/public", "url": "/storage", "visibility": "public"},
    },
    "links": {"public/storage": "storage/app/public"},   # `shokunin storage:link`
}
