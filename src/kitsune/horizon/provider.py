from __future__ import annotations


from kitsune.foundation.provider import ServiceProvider


def _commands() -> list[type]:
    from kitsune.console.command import Command

    class Horizon(Command):
        signature = "horizon {--environment= : The environment name} {--in-process : Run workers as tasks inside this process (development)} {--interval=1 : Seconds between reconciliations}"
        description = "Start a master supervisor in the foreground"
        boots_services = True

        async def handle(self) -> int:
            from kitsune.horizon import InProcessSpawner, Master

            master = Master(self.app, self.option("environment"), InProcessSpawner(self.app) if self.option("in-process") else None)
            self.info(f"Horizon started successfully ({master.environment}).")
            try:
                await master.run(float(self.option("interval")))
            except KeyboardInterrupt:
                pass
            return 0

    class HorizonStatus(Command):
        signature = "horizon:status"
        description = "Get the current status of Horizon"

        async def handle(self) -> int:
            status = await self.app.make("horizon").status()
            if status == "inactive":
                self.error("Horizon is inactive.")
                return 2
            (self.warn if status == "paused" else self.info)(f"Horizon is {status}.")
            return 0

    class HorizonPause(Command):
        signature = "horizon:pause"
        description = "Pause the master supervisor"

        async def handle(self) -> int:
            await self.app.make("horizon").pause()
            self.info("Sending pause signal to the master supervisors.")
            return 0

    class HorizonContinue(Command):
        signature = "horizon:continue"
        description = "Instruct the master supervisor to continue processing jobs"

        async def handle(self) -> int:
            await self.app.make("horizon").resume()
            self.info("Sending continue signal to the master supervisors.")
            return 0

    class HorizonTerminate(Command):
        signature = "horizon:terminate"
        description = "Terminate the master supervisor so it can be restarted"

        async def handle(self) -> int:
            count = await self.app.make("horizon").request_terminate()
            self.info(f"Sending terminate signal to {count} master supervisor(s).")
            return 0

    class HorizonClear(Command):
        signature = "horizon:clear {--queue= : The name of the queue to clear} {--connection= : The queue connection}"
        description = "Delete all of the jobs from the specified queue"

        async def handle(self) -> int:
            removed = await self.app.make("horizon").clear(self.option("queue"), self.option("connection"))
            self.info(f"Deleted {removed} job(s) from the queue.")
            return 0

    class HorizonForget(Command):
        signature = "horizon:forget {id? : The ID of the failed job} {--all : Delete all failed jobs}"
        description = "Delete a failed queue job"

        async def handle(self) -> int:
            failed = self.app.make("queue").failed
            if self.option("all"):
                await failed.flush()
                self.info("All failed jobs deleted successfully.")
                return 0
            if not self.argument("id") or not await failed.forget(self.argument("id")):
                self.error("No failed job matches the given ID.")
                return 1
            self.info("Failed job deleted successfully.")
            return 0

    class HorizonSnapshot(Command):
        signature = "horizon:snapshot"
        description = "Store a snapshot of the queue metrics"

        async def handle(self) -> int:
            data = await self.app.make("horizon").snapshot()
            self.info(f"Snapshot stored: {len(data['workload'])} queue(s), {data['stats']['jobs_past_hour']} job(s) in the past hour.")
            return 0

    class HorizonList(Command):
        signature = "horizon:list"
        description = "List all of the deployed master supervisors"

        async def handle(self) -> int:
            masters = await self.app.make("horizon").masters()
            if not masters:
                self.warn("No master supervisors are running.")
                return 0
            self.table(["Master", "Status", "Supervisors", "Processes"], [[m["name"], m["status"], len(m["supervisors"]), sum(sum(s["processes"].values()) for s in m["supervisors"])] for m in masters])
            return 0

    return [Horizon, HorizonStatus, HorizonPause, HorizonContinue, HorizonTerminate, HorizonClear, HorizonForget, HorizonSnapshot, HorizonList]


class HorizonServiceProvider(ServiceProvider):
    def register(self) -> None:
        from kitsune.horizon import HorizonManager

        config = self.app.make("config")
        for key, default in (("path", "horizon"), ("middleware", ["web"]), ("store", None), ("trim", {"recent": 60, "failed": 10080, "metrics": 1440}), ("environments", {}), ("waits", {})):
            if not config.has(f"horizon.{key}"):
                config.set(f"horizon.{key}", default)
        self.app.singleton("horizon", lambda c: HorizonManager(c))
        self.app.alias("horizon", HorizonManager)
        self.commands(_commands())

    def boot(self) -> None:
        from kitsune.horizon.dashboard import DashboardController
        from kitsune.queue.events import JobFailed, JobProcessed, JobProcessing, JobQueued

        events, horizon = self.app.make("events"), self.app.make("horizon")
        events.listen(JobQueued, horizon.on_queued)
        events.listen(JobProcessing, horizon.on_processing)
        events.listen(JobProcessed, horizon.on_processed)
        events.listen(JobFailed, horizon.on_failed)
        config = self.app.make("config")
        controller, router = DashboardController(self.app), self.app.make("router")
        prefix = "/" + str(config.get("horizon.path", "horizon")).strip("/")
        middleware = list(config.get("horizon.middleware", ["web"]))
        group = router.prefix(prefix).middleware(*middleware)
        with group:
            router.get("", controller.index).name("horizon.index")
            router.get("/api/stats", controller.stats).name("horizon.stats")
            router.get("/api/masters", controller.masters).name("horizon.masters")
            router.get("/api/workload", controller.workload).name("horizon.workload")
            router.get("/api/jobs/recent", controller.recent).name("horizon.jobs.recent")
            router.get("/api/jobs/failed", controller.failed).name("horizon.jobs.failed")
            router.post("/api/jobs/retry/{job_id}", controller.retry).name("horizon.jobs.retry")
            router.get("/api/jobs/{job_id}", controller.job).name("horizon.jobs.show")
            router.get("/api/metrics/{kind}", controller.metrics).name("horizon.metrics")
            router.get("/api/monitoring", controller.monitoring).name("horizon.monitoring")
            router.post("/api/monitoring", controller.monitor).name("horizon.monitoring.store")
            router.delete("/api/monitoring/{tag}", controller.stop_monitoring).name("horizon.monitoring.destroy")
