from kitsune.support import env

config = {
    "default": env("MAIL_MAILER", "log"),               # "log" writes messages to the log: nothing is ever sent until you configure smtp
    "mailers": {
        "smtp": {
            "transport": "smtp", "host": env("MAIL_HOST", "127.0.0.1"), "port": int(env("MAIL_PORT", 587)),
            "username": env("MAIL_USERNAME"), "password": env("MAIL_PASSWORD"), "encryption": env("MAIL_ENCRYPTION", "tls"),
        },
    },
    "from": {"address": env("MAIL_FROM_ADDRESS", "hello@example.com"), "name": env("MAIL_FROM_NAME", env("APP_NAME", "Kitsune"))},
}
