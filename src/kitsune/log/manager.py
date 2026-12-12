"""Logging channels (Laravel's ``Log``) on top of the standard library."""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
from typing import Any

LEVELS = {
    "debug": logging.DEBUG, "info": logging.INFO, "notice": logging.INFO + 5, "warning": logging.WARNING,
    "error": logging.ERROR, "critical": logging.CRITICAL, "alert": logging.CRITICAL + 5, "emergency": logging.CRITICAL + 10,
}
logging.addLevelName(LEVELS["notice"], "NOTICE")
logging.addLevelName(LEVELS["alert"], "ALERT")
logging.addLevelName(LEVELS["emergency"], "EMERGENCY")

_FMT = logging.Formatter("[%(asctime)s] %(name)s.%(levelname)s: %(message)s")


class Channel:
    def __init__(self, name: str, loggers: list[logging.Logger]) -> None:
        self.name = name
        self._loggers = loggers

    def log(self, level: str, message: str, context: dict[str, Any] | None = None, exc_info: Any = None) -> None:
        from kitsune.support.context import Context

        context = {**Context.all(), **(context or {})} or None           # shared Context rides along in every log line
        if context:
            message = f"{message} {json.dumps(context, default=str)}"
        for lg in self._loggers:
            lg.log(LEVELS[level], message, exc_info=exc_info)

    def debug(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("debug", m, context, **kw)
    def info(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("info", m, context, **kw)
    def notice(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("notice", m, context, **kw)
    def warning(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("warning", m, context, **kw)
    def error(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("error", m, context, **kw)
    def critical(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("critical", m, context, **kw)
    def alert(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("alert", m, context, **kw)
    def emergency(self, m: str, context: dict | None = None, **kw: Any) -> None: self.log("emergency", m, context, **kw)


class LogManager:
    def __init__(self, app: Any) -> None:
        self.app = app
        self._channels: dict[str, Channel] = {}
        self._handlers: list[logging.Handler] = []

    def channel(self, name: str | None = None) -> Channel:
        cfg_root = self.app.make("config").get("logging", {})
        name = name or cfg_root.get("default", "stack")
        if name not in self._channels:
            self._channels[name] = self._build(name, cfg_root.get("channels", {}))
        return self._channels[name]

    def _build(self, name: str, channels: dict[str, Any]) -> Channel:
        cfg = channels.get(name)
        if cfg is None:
            raise KeyError(f"Log channel [{name}] is not defined.")
        driver = cfg.get("driver")
        if driver == "stack":
            loggers: list[logging.Logger] = []
            for sub in cfg.get("channels", []):
                loggers.extend(self.channel(sub)._loggers)
            return Channel(name, loggers)
        logger = logging.getLogger(f"kitsune.{id(self)}.{name}")
        logger.handlers.clear()
        logger.propagate = False
        level = LEVELS.get(str(cfg.get("level", "debug")).lower(), logging.DEBUG)
        logger.setLevel(level)
        handler: logging.Handler
        if driver == "single":
            path = self.app.resolve_path(cfg.get("path", "storage/logs/kitsune.log"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            handler = logging.FileHandler(path, encoding="utf-8")
        elif driver == "daily":
            path = self.app.resolve_path(cfg.get("path", "storage/logs/kitsune.log"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            handler = logging.handlers.TimedRotatingFileHandler(path, when="midnight", backupCount=int(cfg.get("days", 14)), encoding="utf-8")
        elif driver == "stderr":
            handler = logging.StreamHandler(sys.stderr)
        elif driver == "null":
            handler = logging.NullHandler()
        else:
            raise ValueError(f"Unsupported log driver [{driver}].")
        handler.setFormatter(_FMT)
        logger.addHandler(handler)
        self._handlers.append(handler)
        return Channel(name, [logger])

    def close(self) -> None:
        for h in self._handlers:
            h.close()
        self._handlers.clear()
        self._channels.clear()

    def __getattr__(self, item: str) -> Any:
        if item in LEVELS or item == "log":
            return getattr(self.channel(), item)
        raise AttributeError(item)
