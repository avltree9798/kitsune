from kitsune.foundation import ServiceProvider


class AppServiceProvider(ServiceProvider):
    def register(self) -> None:
        """Bind things into the container."""

    def boot(self) -> None:
        """Bootstrap application services: gates, rate limiters, view composers..."""
