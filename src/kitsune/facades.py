"""Facades: ``from kitsune.facades import Route, DB, Auth, ...`` — static-looking access to container services."""

from __future__ import annotations

from typing import Any

from kitsune.support.facade import Facade


class Route(Facade):
    accessor = "router"


class DB(Facade):
    accessor = "db"


class Schema(Facade):
    accessor = "schema"


class Auth(Facade):
    accessor = "auth"


class Hash(Facade):
    accessor = "hash"


class Cache(Facade):
    accessor = "cache"


class Config(Facade):
    accessor = "config"


class Gate(Facade):
    accessor = "gate"


class Log(Facade):
    accessor = "log"


class App(Facade):
    accessor = "app"


class URL(Facade):
    accessor = "url"


class View(Facade):
    accessor = "view"


class Session(Facade):
    accessor = "session.store"


class Shokunin(Facade):
    """The console kernel: ``Shokunin.command('greet {name}', fn)``."""

    accessor = "console"


class Feature(Facade):
    accessor = "feature"


class Search(Facade):
    accessor = "scout"


class Vite(Facade):
    accessor = "vite"


class Livewire(Facade):
    accessor = "livewire"


class Volt(Facade):
    accessor = "volt"


class Folio(Facade):
    accessor = "folio"


class Octane(Facade):
    accessor = "octane"


class Pulse(Facade):
    accessor = "pulse"


class Telescope(Facade):
    accessor = "telescope"


class Horizon(Facade):
    accessor = "horizon"


class Socialite(Facade):
    accessor = "socialite"


class Storage(Facade):
    accessor = "filesystem"


class Crypt(Facade):
    accessor = "crypt"


class Queue(Facade):
    accessor = "queue"

    @classmethod
    def fake(cls) -> Any:
        return cls.get_facade_root().fake()


class Bus(Facade):
    accessor = "bus"


class Mail(Facade):
    accessor = "mail"

    @classmethod
    def fake(cls) -> Any:
        return cls.get_facade_root().fake()


class Notification(Facade):
    accessor = "notifications"

    @classmethod
    def fake(cls) -> Any:
        return cls.get_facade_root().fake()


class Schedule(Facade):
    accessor = "schedule"


class Process(Facade):
    accessor = "process"


class Lang(Facade):
    accessor = "translator"


class Broadcast(Facade):
    accessor = "broadcast"

    @classmethod
    def fake(cls) -> Any:
        return cls.get_facade_root().fake()


class Password(Facade):
    accessor = "auth.password"


class Http(Facade):
    accessor = "http"


class Concurrency(Facade):
    accessor = "concurrency"


class Redis(Facade):
    accessor = "redis"


class RateLimiter(Facade):
    accessor = "rate.limiter"


class Event(Facade):
    accessor = "events"

    @classmethod
    def fake(cls) -> Any:
        from kitsune.events.dispatcher import EventFake

        fake = EventFake()
        cls.swap(fake)
        cls.get_facade_application().instance("events", fake)   # code resolving "events" from the container gets the fake too
        return fake


__all__ = [
    "App", "Auth", "Broadcast", "Cache", "Concurrency", "Config", "DB", "Event", "Gate", "Hash", "Http", "Lang", "Log", "Bus", "Mail", "Notification", "Password", "Process", "Queue", "RateLimiter", "Redis", "Route", "Schedule", "Schema", "Storage", "Crypt",
    "Feature", "Horizon", "Pulse", "Folio", "Livewire", "Octane", "Search", "Telescope", "Vite", "Volt", "Session", "Shokunin", "Socialite", "URL", "View",
]
