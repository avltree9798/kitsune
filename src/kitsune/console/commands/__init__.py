from kitsune.console.commands.core import (
    AboutCommand, ConfigShow, InspireCommand, KeyGenerate, ListCommand, RouteList, Serve, TestCommand, Tinker,
)
from kitsune.console.commands.database import DbSeed, Migrate, MigrateFresh, MigrateRefresh, MigrateReset, MigrateRollback, MigrateStatus
from kitsune.console.commands.make import (
    MakeCommand, MakeController, MakeEvent, MakeFactory, MakeListener, MakeMiddleware, MakeMigration, MakeModel,
    MakePolicy, MakeProvider, MakeRequest, MakeResource, MakeSeeder, MakeTest, MigrateDiff,
)

BUILTIN = [
    ListCommand, AboutCommand, InspireCommand, KeyGenerate, RouteList, ConfigShow, Serve, TestCommand, Tinker,
    Migrate, MigrateStatus, MigrateRollback, MigrateReset, MigrateFresh, MigrateRefresh, DbSeed,
    MakeModel, MakeController, MakeRequest, MakeMiddleware, MakeProvider, MakeSeeder, MakeFactory, MakeCommand,
    MakePolicy, MakeResource, MakeEvent, MakeListener, MakeTest, MakeMigration, MigrateDiff,
]
