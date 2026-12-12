from kitsune.foundation.provider import ServiceProvider
from kitsune.scheduling.cron import CronError, CronExpression
from kitsune.scheduling.schedule import Schedule, ScheduledEvent


class SchedulingServiceProvider(ServiceProvider):
    def register(self) -> None:
        self.app.singleton("schedule", lambda c: Schedule(c))
        self.app.alias("schedule", Schedule)


__all__ = ["CronError", "CronExpression", "Schedule", "ScheduledEvent", "SchedulingServiceProvider"]
