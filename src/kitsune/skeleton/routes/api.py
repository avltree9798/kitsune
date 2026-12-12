from kitsune.facades import Route

Route.get("/ping", lambda: {"pong": True})
