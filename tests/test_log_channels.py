"""Syslog (real UDP datagrams), errorlog, Slack (real HTTP socket) and custom channels."""
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from kitsune.log.manager import LogManager


def manager(app, channels, default):
    app.make("config").set("logging", {"default": default, "channels": channels})
    return LogManager(app)


def test_syslog_sends_rfc3164_datagrams_with_the_ident_and_facility(app):
    sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sink.bind(("127.0.0.1", 0))
    sink.settimeout(3)
    log = manager(app, {"sys": {"driver": "syslog", "address": ["127.0.0.1", sink.getsockname()[1]], "facility": "local3", "ident": "shop"}}, "sys")
    log.warning("disk almost full", {"free": "2%"})
    datagram = sink.recv(2048).decode()
    assert datagram.startswith("<156>") and "shop: WARNING disk almost full" in datagram and '"free": "2%"' in datagram           # local3 (19) * 8 + warning (4)
    fallback = manager(app, {"sys": {"driver": "syslog", "address": ("127.0.0.1", sink.getsockname()[1]), "facility": "nonsense"}}, "sys")
    fallback.error("x")
    assert sink.recv(2048).decode().startswith("<11>")                                                                              # unknown facility: LOG_USER (1) * 8 + error (3)
    log.close()
    fallback.close()
    sink.close()


def test_errorlog_writes_plain_lines_to_stderr(app, capsys):
    log = manager(app, {"e": {"driver": "errorlog", "level": "warning"}}, "e")
    log.info("hidden")
    log.error("shown")
    log.close()
    assert capsys.readouterr().err == "ERROR: shown\n"


class Hook(BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):
        Hook.received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):
        pass


def test_slack_posts_records_at_or_above_the_level_without_blocking(app):
    Hook.received = []
    server = HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        log = manager(app, {"s": {"driver": "slack", "url": f"http://127.0.0.1:{server.server_port}/hook", "username": "Alarm", "emoji": ":fire:"}}, "s")
        log.error("below the default level")
        log.critical("database is down", {"host": "db1"})
        log.emergency("everything is down")
        for handler in log._handlers:
            handler.flush()
        assert len(Hook.received) == 2 and Hook.received[0]["username"] == "Alarm" and Hook.received[0]["icon_emoji"] == ":fire:"
        first = Hook.received[0]["attachments"][0]
        assert first["title"].startswith("CRITICAL: database is down") and first["color"] == "#b71c1c" and '"host": "db1"' in first["text"] and Hook.received[1]["attachments"][0]["title"].startswith("EMERGENCY")
        verbose = manager(app, {"s": {"driver": "slack", "url": f"http://127.0.0.1:{server.server_port}/hook", "level": "debug"}}, "s")
        for method in ("debug", "info", "warning", "error"):
            getattr(verbose, method)("m")
        for handler in verbose._handlers:
            handler.flush()
        assert [a["attachments"][0]["color"] for a in Hook.received[2:]] == ["#9e9e9e", "#36a64f", "#ffb300", "#e53935"]
        log.close()
        verbose.close()
    finally:
        server.shutdown()


def test_slack_never_raises_when_the_webhook_is_unreachable_and_needs_a_url(app):
    log = manager(app, {"s": {"driver": "slack", "url": "http://127.0.0.1:1/unreachable"}}, "s")
    log.critical("nobody will hear this")
    for handler in log._handlers:
        handler.flush()
    log.close()
    with pytest.raises(ValueError, match="needs a webhook 'url'"):
        manager(app, {"s": {"driver": "slack"}}, "s").channel("s")


def test_custom_channels_and_stacks_of_new_drivers(app, capsys, tmp_path):
    log = manager(app, {"c": {"driver": "custom", "via": "test_log_channels:build_logger"}, "multi": {"driver": "custom", "via": "test_log_channels:build_many"},
                        "e": {"driver": "errorlog"}, "stack": {"driver": "stack", "channels": ["c", "e"]}}, "stack")
    log.error("to both")
    assert CAPTURED == ["to both"] and "ERROR: to both" in capsys.readouterr().err
    log.channel("multi").info("fan out")
    assert CAPTURED[-2:] == ["fan out", "fan out"]


CAPTURED: list = []


class Capture(logging.Handler):
    def emit(self, record):
        CAPTURED.append(record.getMessage())


def build_logger(config):
    logger = logging.getLogger("custom-one")
    logger.handlers = [Capture()]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger


def build_many(config):
    return [build_logger(config), build_logger(config)]
