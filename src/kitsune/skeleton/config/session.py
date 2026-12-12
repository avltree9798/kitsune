from kitsune.support import env

config = {
    "driver": env("SESSION_DRIVER", "file"),
    "lifetime": int(env("SESSION_LIFETIME", 120)),
    "cookie": "kitsune_session",
    "same_site": "lax",
    "http_only": True,
    "secure": env("SESSION_SECURE_COOKIE", False),
}
