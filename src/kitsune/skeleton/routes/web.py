from kitsune.facades import Route
from kitsune.helpers import view

Route.get("/", lambda: view("welcome")).name("home")
