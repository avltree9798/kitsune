from kitsune.foundation.provider import ServiceProvider
from kitsune.log.manager import Channel, LogManager


class LogServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("log", lambda c: LogManager(c))
        self.app.alias("log", LogManager)

    async def shutdown(self) -> None:
        if self.app.bound("log"):
            self.app.make("log").close()


__all__ = ["Channel", "LogManager", "LogServiceProvider"]
