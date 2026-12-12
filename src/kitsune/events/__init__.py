from kitsune.events.dispatcher import Dispatcher, EventFake
from kitsune.foundation.provider import ServiceProvider


class EventServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("events", lambda c: Dispatcher(c))
        self.app.alias("events", Dispatcher)


__all__ = ["Dispatcher", "EventFake", "EventServiceProvider"]
