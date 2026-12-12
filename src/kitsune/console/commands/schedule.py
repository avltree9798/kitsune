"""``schedule:run``, ``schedule:work``, ``schedule:list``."""

from __future__ import annotations

import asyncio
import datetime as _dt

from kitsune.console.command import Command


class ScheduleRun(Command):
    signature = "schedule:run"
    description = "Run the scheduled tasks that are due now"

    async def handle(self) -> int:
        schedule = self.app.make("schedule")
        ran = await schedule.run_due()
        if not ran:
            self.info("No scheduled commands are ready to run.")
        for event in ran:
            self.line(f"  Running [{event.description}]" + (self.out.styled("  FAILED", "31") if event.last_exception else self.out.styled("  DONE", "32")))
        return 1 if any(e.last_exception for e in ran) else 0


class ScheduleWork(Command):
    signature = "schedule:work {--max-minutes= : Stop after N minutes (default: run forever)}"
    description = "Start the schedule worker: runs schedule:run every minute"

    async def handle(self) -> int:
        schedule = self.app.make("schedule")
        deadline = _dt.datetime.now() + _dt.timedelta(minutes=float(self.option("max-minutes"))) if self.option("max-minutes") else None
        self.info("Schedule worker started successfully.")
        while True:
            now = _dt.datetime.now()
            for event in await schedule.run_due(now):
                self.line(f"  Running [{event.description}]")
            if deadline and now >= deadline:
                return 0
            await asyncio.sleep(60 - _dt.datetime.now().second)            # wake at the start of the next minute


class ScheduleList(Command):
    signature = "schedule:list"
    description = "List all scheduled tasks"

    async def handle(self) -> int:
        events = self.app.make("schedule").events
        if not events:
            self.warn("No scheduled tasks have been defined.")
            return 0
        now = _dt.datetime.now()
        self.table(["Expression", "Task", "Next due"], [[e.expression, e.description, (e.next_due(now) or "never").__str__()] for e in events])
        return 0
