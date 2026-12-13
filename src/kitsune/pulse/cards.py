"""The data behind each dashboard card (the dashboard is a thin renderer over these)."""

from __future__ import annotations

import json
import time
from typing import Any

from kitsune.pulse.storage import INTERVALS

LIMIT = 101


def _split(key: str) -> list[Any]:
    try:
        parts = json.loads(key)
        return parts if isinstance(parts, list) else [key]
    except ValueError:
        return [key]


async def servers(pulse: Any, interval: int) -> dict[str, Any]:
    storage, now = pulse.storage(), time.time()
    systems = await storage.values("system")
    out = []
    for system in sorted(systems, key=lambda s: s["key"]):
        key = system["key"]
        series = {}
        for name in ("cpu", "memory"):
            data = await storage.series(name, "avg", interval, key, now)
            series[name] = data[name]
        out.append({"slug": key, **(system["value"] if isinstance(system["value"], dict) else {}), "updated_at": system["timestamp"], "series": series})
    return {"servers": out, "interval": interval}


async def usage(pulse: Any, interval: int, kind: str = "requests") -> dict[str, Any]:
    type_ = {"requests": "user_request", "slow_requests": "slow_user_request", "jobs": "user_job"}[kind]
    rows = await pulse.storage().aggregate(type_, "count", interval, "count", "desc", 10)
    users = await pulse.resolve_users([r["key"] for r in rows])
    by_id = {str(u["id"]): u for u in users}
    return {"kind": kind, "users": [{**by_id.get(r["key"], {"id": r["key"], "name": r["key"], "extra": ""}), "count": r["count"]} for r in rows]}


async def queues(pulse: Any, interval: int) -> dict[str, Any]:
    storage = pulse.storage()
    kinds = ["queued", "processing", "processed", "failed"]
    series = await storage.series(kinds, "count", interval)
    totals = {k: await storage.aggregate_total(k, "count", interval) for k in kinds}
    return {"series": series, "totals": totals}


async def cache(pulse: Any, interval: int) -> dict[str, Any]:
    storage = pulse.storage()
    hits, misses = await storage.aggregate_total("cache_hit", "count", interval), await storage.aggregate_total("cache_miss", "count", interval)
    keys: dict[str, dict[str, float]] = {}
    for kind, name in (("cache_hit", "hits"), ("cache_miss", "misses")):
        for row in await storage.aggregate(kind, "count", interval, "count", "desc", LIMIT):
            keys.setdefault(row["key"], {"hits": 0, "misses": 0})[name] = row["count"]
    rows = [{"key": k, **v, "rate": v["hits"] / (v["hits"] + v["misses"]) if v["hits"] + v["misses"] else 0.0} for k, v in keys.items()]
    rows.sort(key=lambda r: r["hits"] + r["misses"], reverse=True)
    return {"hits": hits, "misses": misses, "rate": hits / (hits + misses) if hits + misses else None, "keys": rows[:LIMIT]}


async def slow_queries(pulse: Any, interval: int, order: str = "max") -> dict[str, Any]:
    rows = await pulse.storage().aggregate("slow_query", ["count", "max"], interval, order, "desc", LIMIT)
    out = []
    for row in rows:
        sql, location = (_split(row["key"]) + [None, None])[:2]
        out.append({"sql": sql, "location": location, "count": row["count"], "slowest": row["max"]})
    return {"queries": out}


async def exceptions(pulse: Any, interval: int, order: str = "count") -> dict[str, Any]:
    rows = await pulse.storage().aggregate("exception", ["count", "max"], interval, order, "desc", LIMIT)
    out = []
    for row in rows:
        class_, location = (_split(row["key"]) + [None, None])[:2]
        out.append({"class": class_, "location": location, "count": row["count"], "latest": row["max"]})
    return {"exceptions": out}


async def slow_requests(pulse: Any, interval: int, order: str = "max") -> dict[str, Any]:
    rows = await pulse.storage().aggregate("slow_request", ["count", "max"], interval, order, "desc", LIMIT)
    out = []
    for row in rows:
        method, uri, action = (_split(row["key"]) + [None, None, None])[:3]
        out.append({"method": method, "uri": uri, "action": action, "count": row["count"], "slowest": row["max"]})
    return {"requests": out}


async def slow_jobs(pulse: Any, interval: int, order: str = "max") -> dict[str, Any]:
    rows = await pulse.storage().aggregate("slow_job", ["count", "max"], interval, order, "desc", LIMIT)
    return {"jobs": [{"job": r["key"], "count": r["count"], "slowest": r["max"]} for r in rows]}


async def slow_outgoing_requests(pulse: Any, interval: int, order: str = "max") -> dict[str, Any]:
    rows = await pulse.storage().aggregate("slow_outgoing_request", ["count", "max"], interval, order, "desc", LIMIT)
    out = []
    for row in rows:
        method, uri = (_split(row["key"]) + [None, None])[:2]
        out.append({"method": method, "uri": uri, "count": row["count"], "slowest": row["max"]})
    return {"requests": out}


CARDS = {"servers": servers, "usage": usage, "queues": queues, "cache": cache, "slow_queries": slow_queries, "exceptions": exceptions, "slow_requests": slow_requests,
         "slow_jobs": slow_jobs, "slow_outgoing_requests": slow_outgoing_requests}
__all__ = ["CARDS", "INTERVALS"]
