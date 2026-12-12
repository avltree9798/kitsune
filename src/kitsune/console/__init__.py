from kitsune.console.command import Command
from kitsune.console.kernel import ConsoleKernel
from kitsune.foundation.provider import ServiceProvider


class ConsoleServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("console", lambda c: ConsoleKernel(c))
        self.app.alias("console", ConsoleKernel)


__all__ = ["Command", "ConsoleKernel", "ConsoleServiceProvider"]
