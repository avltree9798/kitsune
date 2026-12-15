from kitsune.console.commands.core import (
    AboutCommand, ConfigShow, Down, Up, InspireCommand, KeyGenerate, ListCommand, RouteList, Serve, TestCommand, Tinker,
)
from kitsune.console.commands.database import DbSeed, HoshikoMigrations, Migrate, MigrateFresh, MigrateRefresh, MigrateReset, MigrateRollback, MigrateStatus
from kitsune.console.commands.make import (
    MakeCommand, MakeController, MakeEvent, MakeFactory, MakeListener, MakeMiddleware, MakeMigration, MakeModel,
    MakePolicy, MakeProvider, MakeRequest, MakeResource, MakeSeeder, MakeTest, MigrateDiff,
)

from kitsune.console.commands.queue import (
    CacheClear, CacheTable, NotificationsTable, PasswordResetTable, QueueClear, QueueFailed, QueueFailedTable, QueueFlush, QueueForget,
    QueueListen, QueueRestart, QueueRetry, QueueSize, QueueTable, QueueWork, SessionTable,
)

from kitsune.console.commands.schedule import ScheduleList, ScheduleRun, ScheduleWork

from kitsune.console.commands.extra import (
    DbShow, DbTable, EnvCommand, EventList, MakeChannel, MakeException, MakeJob, MakeMail, MakeNotification, MakeObserver, MakeRule,
    MakeScope, MakeView, StorageLink, VendorPublish, ViewCache, ViewClear,
)
from kitsune.envoy import commands as _envoy_commands
from kitsune.octane import commands as _octane_commands
from kitsune.console.commands.environments import HomesteadMake, SailInstall
from kitsune.console.commands.tooling import Pint

BUILTIN = [
    Down, Up, ListCommand, AboutCommand, InspireCommand, KeyGenerate, RouteList, ConfigShow, Serve, TestCommand, Tinker,
    Migrate, MigrateStatus, MigrateRollback, MigrateReset, MigrateFresh, MigrateRefresh, DbSeed, HoshikoMigrations,
    MakeModel, MakeController, MakeRequest, MakeMiddleware, MakeProvider, MakeSeeder, MakeFactory, MakeCommand,
    MakePolicy, MakeResource, MakeEvent, MakeListener, MakeTest, MakeMigration, MigrateDiff,
    CacheClear, CacheTable, NotificationsTable, PasswordResetTable, QueueClear, QueueFailed, QueueFailedTable, QueueFlush, QueueForget,
    QueueListen, QueueRestart, QueueRetry, QueueSize, QueueTable, QueueWork, SessionTable, ScheduleList, ScheduleRun, ScheduleWork,
    DbShow, DbTable, EnvCommand, EventList, MakeChannel, MakeException, MakeJob, MakeMail, MakeNotification, MakeObserver, MakeRule,
    MakeScope, MakeView, StorageLink, VendorPublish, ViewCache, ViewClear, Pint, SailInstall, HomesteadMake, *_envoy_commands(), *_octane_commands(),
]
