from pathlib import Path

from kitsune.foundation import Application

BASE = Path(__file__).resolve().parent.parent

app = (
    Application.configure(BASE)
    .with_routing(web="routes/web.py", api="routes/api.py", health="/up")
    .with_middleware(lambda m: m.alias({}))
    .create()
)

import runpy

runpy.run_path(str(BASE / "routes" / "channels.py"))
