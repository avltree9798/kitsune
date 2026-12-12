from kitsune.foundation.provider import ServiceProvider
from kitsune.view.factory import View, ViewFactory, view


class ViewServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("view", lambda c: ViewFactory(c))
        self.app.alias("view", ViewFactory)


__all__ = ["View", "ViewFactory", "ViewServiceProvider", "view"]
