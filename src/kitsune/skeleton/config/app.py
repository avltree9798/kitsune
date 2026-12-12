from kitsune.support import env

config = {
    "name": env("APP_NAME", "Kitsune"),
    "env": env("APP_ENV", "production"),
    "debug": env("APP_DEBUG", False),
    "url": env("APP_URL", "http://localhost:8000"),
    "key": env("APP_KEY"),
    "timezone": "UTC",
    # Proxies whose X-Forwarded-For header may be trusted, e.g. ["10.0.0.0/8"]
    "trusted_proxies": [],
}
