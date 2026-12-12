from pathlib import Path

from kitsune.foundation import Application

from bootstrap.providers import PROVIDERS

app = (
    Application.configure(Path(__file__).resolve().parent.parent)
    .with_providers(PROVIDERS)
    .with_routing(
        web="routes/web.py",
        api="routes/api.py",
        commands="routes/console.py",
        health="/up",
    )
    .with_middleware(lambda middleware: None)
    .with_exceptions(lambda exceptions: None)
    .create()
)
