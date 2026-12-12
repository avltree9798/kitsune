from kitsune.support import env

config = {
    "default": env("BROADCAST_DRIVER", "null"),         # "log", "redis" (several processes) or "null" (no socket endpoint is exposed)
    "allowed_origins": [],                               # browsers on these origins may open the socket; empty means same-origin only
}
