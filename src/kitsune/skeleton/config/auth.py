config = {
    "defaults": {"guard": "web"},
    "guards": {
        "web": {"driver": "session", "provider": "users"},
        "api": {"driver": "token", "provider": "users", "input_key": "api_token", "storage_key": "api_token"},
    },
    "providers": {"users": {"driver": "model", "model": "app.models.user.User"}},
    "home": "/",
}
