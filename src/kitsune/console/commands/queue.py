"""``queue:*`` commands and the table-migration generators."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime
from pathlib import Path

from kitsune.console.command import Command


class QueueWork(Command):
    signature = ("queue:work {connection? : The queue connection} {--queue=* : Queues to work, in priority order} {--sleep=3 : Seconds to wait when empty} "
                 "{--once : Process a single job} {--stop-when-empty : Exit when the queue is empty} {--max-jobs= : Stop after N jobs} "
                 "{--max-time= : Stop after N seconds} {--tries= : Override the job's tries}")
    description = "Start processing jobs on the queue"

    async def handle(self) -> int:
        from kitsune.queue.worker import QueueConnectionError, Worker

        worker = Worker(self.app)
        max_jobs = 1 if self.option("once") else (int(self.option("max-jobs")) if self.option("max-jobs") else None)
        queues = self.option("queue") or None
        if not self.option("stop-when-empty") and not max_jobs:
            self.info("Processing jobs from the queue.")
        try:
            done = await worker.run(
                self.argument("connection"), queues, float(self.option("sleep")), max_jobs,
                float(self.option("max-time")) if self.option("max-time") else None, bool(self.option("stop-when-empty")),
                int(self.option("tries")) if self.option("tries") else None,
            )
        except QueueConnectionError as exc:
            self.error(str(exc))
            return 1
        self.line(f"Processed {done} job(s).")
        return 0


class QueueListen(QueueWork):
    signature = QueueWork.signature.replace("queue:work", "queue:listen", 1)
    description = "Listen to a given queue (alias of queue:work; restart picks up new code)"


class QueueFailed(Command):
    signature = "queue:failed"
    description = "List all of the failed queue jobs"

    async def handle(self) -> int:
        rows = await self.app.make("queue").failed.all()
        if not rows:
            self.info("No failed jobs found.")
            return 0
        self.table(["ID", "Connection", "Queue", "Job", "Failed at"], [
            [r["uuid"], r["connection"], r["queue"], json.loads(r["payload"]).get("job", "?"), r["failed_at"]] for r in rows])
        return 0


class QueueRetry(Command):
    signature = "queue:retry {id* : The ID of the failed job, or 'all'}"
    description = "Retry a failed queue job"

    async def handle(self) -> int:
        manager = self.app.make("queue")
        ids = self.argument("id")
        rows = await manager.failed.all() if ids == ["all"] else [r for i in ids if (r := await manager.failed.find(i))]
        if not rows:
            self.error("No matching failed jobs.")
            return 1
        for row in rows:
            payload = json.loads(row["payload"])
            payload.update({"id": uuid.uuid4().hex, "attempts": 0})
            await manager.push_payload(payload, row["connection"], row["queue"])
            await manager.failed.forget(row["uuid"])
            self.line(f"The failed job [{row['uuid']}] has been pushed back onto the queue.")
        return 0


class QueueForget(Command):
    signature = "queue:forget {id : The ID of the failed job}"
    description = "Delete a failed queue job"

    async def handle(self) -> int:
        if await self.app.make("queue").failed.forget(self.argument("id")):
            self.info("Failed job deleted successfully.")
            return 0
        self.error("No failed job matches the given ID.")
        return 1


class QueueFlush(Command):
    signature = "queue:flush"
    description = "Flush all of the failed queue jobs"

    async def handle(self) -> int:
        await self.app.make("queue").failed.flush()
        self.info("All failed jobs deleted successfully.")
        return 0


class QueueClear(Command):
    signature = "queue:clear {connection? : The connection} {--queue= : The queue to clear}"
    description = "Delete all of the jobs from the specified queue"

    async def handle(self) -> int:
        n = await self.app.make("queue").clear(self.option("queue"), self.argument("connection"))
        self.info(f"Cleared {n} job(s) from the queue.")
        return 0


class QueueRestart(Command):
    signature = "queue:restart"
    description = "Restart queue worker daemons after their current job (needs a cache store shared with the workers)"

    async def handle(self) -> int:
        await self.app.make("cache").store().forever("queue:restart", time.time())
        self.info("Broadcasting queue restart signal.")
        return 0


class QueueSize(Command):
    signature = "queue:size {--queue= : The queue}"
    description = "Show how many jobs are waiting"

    async def handle(self) -> int:
        self.line(str(await self.app.make("queue").size(self.option("queue"))))
        return 0


JOBS_STUB = '''from kitsune.database import Migration, SchemaBuilder


class {{ Class }}(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("jobs", lambda t: (
            t.id(),
            t.string("queue", 191).index(),
            t.long_text("payload"),
            t.unsigned_tiny_integer("attempts"),
            t.big_integer("reserved_at").nullable(),
            t.big_integer("available_at"),
            t.big_integer("created_at"),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("jobs")
'''
FAILED_STUB = '''from kitsune.database import Migration, SchemaBuilder


class {{ Class }}(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("failed_jobs", lambda t: (
            t.id(),
            t.string("uuid", 64).unique(),
            t.text("connection"),
            t.text("queue"),
            t.long_text("payload"),
            t.long_text("exception"),
            t.timestamp("failed_at"),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("failed_jobs")
'''
CACHE_STUB = '''from kitsune.database import Migration, SchemaBuilder


class {{ Class }}(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("cache", lambda t: (
            t.string("key", 191).unique(),
            t.text("value"),
            t.double("expiration").nullable(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("cache")
'''
SESSIONS_STUB = '''from kitsune.database import Migration, SchemaBuilder


class {{ Class }}(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("sessions", lambda t: (
            t.string("id", 64).unique(),
            t.text("payload"),
            t.big_integer("last_activity"),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("sessions")
'''
NOTIFICATIONS_STUB = '''from kitsune.database import Migration, SchemaBuilder


class {{ Class }}(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("notifications", lambda t: (
            t.string("id", 64).unique(),
            t.string("type"),
            t.string("notifiable_type"),
            t.string("notifiable_id", 64),
            t.text("data"),
            t.timestamp("read_at").nullable(),
            t.timestamps(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("notifications")
'''
PASSWORD_RESETS_STUB = '''from kitsune.database import Migration, SchemaBuilder


class {{ Class }}(Migration):
    async def up(self, schema: SchemaBuilder) -> None:
        await schema.create("password_reset_tokens", lambda t: (
            t.string("email", 191).unique(),
            t.string("token"),
            t.timestamp("created_at").nullable(),
        ))

    async def down(self, schema: SchemaBuilder) -> None:
        await schema.drop_if_exists("password_reset_tokens")
'''


class _TableMigration(Command):
    boots_services = False
    stub = ""
    migration_name = ""

    async def handle(self) -> int:
        directory = Path(self.app.base_path(self.app.make("config").get("database.migrations", "database/migrations")))
        directory.mkdir(parents=True, exist_ok=True)
        if any(directory.glob(f"*_{self.migration_name}.py")):
            self.error(f"A [{self.migration_name}] migration already exists.")
            return 1
        from kitsune.console.stubs import render
        from kitsune.support.str import Str

        file = directory / f"{datetime.now():%Y_%m_%d_%H%M%S}_{self.migration_name}.py"
        file.write_text(render(self.stub, Class=Str.studly(self.migration_name)))
        self.info(f"Migration [{file.relative_to(self.app.base_path())}] created successfully.")
        return 0


class QueueTable(_TableMigration):
    signature = "queue:table"
    description = "Create a migration for the queue jobs database table"
    stub, migration_name = JOBS_STUB, "create_jobs_table"


class QueueFailedTable(_TableMigration):
    signature = "queue:failed-table"
    description = "Create a migration for the failed queue jobs database table"
    stub, migration_name = FAILED_STUB, "create_failed_jobs_table"


class CacheTable(_TableMigration):
    signature = "cache:table"
    description = "Create a migration for the cache database table"
    stub, migration_name = CACHE_STUB, "create_cache_table"


class SessionTable(_TableMigration):
    signature = "session:table"
    description = "Create a migration for the session database table"
    stub, migration_name = SESSIONS_STUB, "create_sessions_table"


class NotificationsTable(_TableMigration):
    signature = "notifications:table"
    description = "Create a migration for the notifications table"
    stub, migration_name = NOTIFICATIONS_STUB, "create_notifications_table"


class PasswordResetTable(_TableMigration):
    signature = "password-reset:table"
    description = "Create a migration for the password reset tokens table"
    stub, migration_name = PASSWORD_RESETS_STUB, "create_password_reset_tokens_table"


class CacheClear(Command):
    signature = "cache:clear {store? : The cache store}"
    description = "Flush the application cache"

    async def handle(self) -> int:
        await self.app.make("cache").store(self.argument("store")).flush()
        self.info("Application cache cleared successfully.")
        return 0
