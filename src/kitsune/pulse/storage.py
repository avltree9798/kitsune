"""Pulse storage: raw entries and values, plus aggregates kept for four periods (1 hour, 6 hours, 24 hours and 7 days), each split into 60 buckets.

Writing an aggregate is a single portable ``UPDATE`` (so concurrent workers add to each other instead of overwriting), falling back to an ``INSERT`` for the first
write of a bucket. Nothing here is specific to one database.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

PERIODS = (60, 360, 1440, 10080)            # minutes; a period is split into 60 buckets, so a bucket lasts ``period`` seconds
AGGREGATES = ("count", "min", "max", "sum", "avg")
INTERVALS = {"1_hour": 60, "6_hours": 360, "24_hours": 1440, "7_days": 10080}


def key_hash(key: str) -> str:
    return hashlib.md5(key.encode("utf-8"), usedforsecurity=False).hexdigest()


def period_for(interval: int) -> int:
    """The smallest stored period that covers ``interval`` minutes."""
    return next((p for p in PERIODS if p >= interval), PERIODS[-1])


class Entry:
    """A recorded datum. Chain ``count()``, ``min()``, ``max()``, ``sum()`` and ``avg()`` to say how it is aggregated; without any it is stored raw only."""

    def __init__(self, type_: str, key: str, value: float | None = None, timestamp: int | None = None) -> None:
        self.type, self.key, self.value = type_, key, value
        self.timestamp = int(timestamp if timestamp is not None else time.time())
        self.aggregates: list[str] = []
        self.keep_raw = True
        self.scale = 1.0

    def _add(self, name: str) -> "Entry":
        if name not in self.aggregates:
            self.aggregates.append(name)
        return self

    def count(self) -> "Entry":
        return self._add("count")

    def min(self) -> "Entry":
        return self._add("min")

    def max(self) -> "Entry":
        return self._add("max")

    def sum(self) -> "Entry":
        return self._add("sum")

    def avg(self) -> "Entry":
        return self._add("avg")

    def only_buckets(self) -> "Entry":
        """Aggregate without keeping the raw row (for high-volume data such as usage counts)."""
        self.keep_raw = False
        return self

    def sampled(self, rate: float) -> "Entry":
        """Counts and sums are scaled up by ``1 / rate`` so sampled data still reports realistic totals."""
        self.scale = 1.0 / rate if 0 < rate < 1 else 1.0
        return self


class Value:
    """A latest-value datum (``Pulse.set``): one row per type and key, replaced on every write."""

    def __init__(self, type_: str, key: str, value: str, timestamp: int | None = None) -> None:
        self.type, self.key, self.value = type_, key, value
        self.timestamp = int(timestamp if timestamp is not None else time.time())


class DatabaseStorage:
    def __init__(self, app: Any) -> None:
        self.app = app

    def _connection(self) -> Any:
        return self.app.make("db").connection(self.app.make("config").get("pulse.connection"))

    def _table(self, name: str) -> Any:
        return self.app.make("db").table(name, self.app.make("config").get("pulse.connection"))

    # -- writing -------------------------------------------------------------------------------------------------------------------------
    async def store(self, entries: list[Entry], values: list[Value]) -> None:
        for entry in entries:
            if entry.keep_raw:
                await self._table("pulse_entries").insert({"timestamp": entry.timestamp, "type": entry.type, "entry_key": entry.key, "key_hash": key_hash(entry.key),
                                                           "value": None if entry.value is None else int(entry.value)})
            for name in entry.aggregates:
                for period in PERIODS:
                    await self._aggregate(entry, name, period)
        for value in values:
            await self._set(value)

    async def _aggregate(self, entry: Entry, name: str, period: int) -> None:
        bucket = entry.timestamp - entry.timestamp % period
        digest = key_hash(entry.key)
        number = float(entry.value if entry.value is not None else 1)
        if name == "count":
            number = entry.scale
        elif name == "sum":
            number = number * entry.scale
        connection = self._connection()
        sql, extra = self._upsert("pulse_aggregates", name, self._dialect(connection), {"value": number})
        await connection.execute(sql, [bucket, period, entry.type, entry.key, digest, name, number, 1 if name == "avg" else None, *extra])

    @staticmethod
    def _dialect(connection: Any) -> str:
        return "mysql" if connection.grammar.__class__.__name__ == "MySQLGrammar" else "other"

    @staticmethod
    def _upsert(table: str, aggregate: str, dialect: str, new: dict[str, Any]) -> tuple[str, list[Any]]:
        """One statement that inserts a bucket or adds to it, whichever applies, so concurrent writers never collide (a failed INSERT would leave locks behind on MySQL).

        Returns the SQL and the extra bindings it needs after the row's own: MySQL repeats the new values as parameters (``VALUES()`` is deprecated and MariaDB has no alias)."""
        extra: list[Any] = []

        def column(name: str) -> str:
            if dialect == "mysql":
                extra.append(new[name])
                return "?"
            return f"excluded.{name}"

        def current(name: str) -> str:
            return name if dialect == "mysql" else f"{table}.{name}"

        value, count = current("value"), current("count")
        if table == "pulse_values":
            updates = f"timestamp = {column('timestamp')}, value = {column('value')}"
            columns, marks, conflict = "timestamp, type, entry_key, key_hash, value", "?, ?, ?, ?, ?", "type, key_hash"
        else:
            columns, marks, conflict = "bucket, period, type, entry_key, key_hash, aggregate, value, count", "?, ?, ?, ?, ?, ?, ?, ?", "bucket, period, type, aggregate, key_hash"
            if aggregate in ("count", "sum"):
                updates = f"value = {value} + {column('value')}"
            elif aggregate in ("min", "max"):
                operator = "<" if aggregate == "min" else ">"
                updates = f"value = CASE WHEN {column('value')} {operator} {value} THEN {column('value')} ELSE {value} END"
            else:
                updates = f"value = ({value} * {count} + {column('value')}) / ({count} + 1), count = {count} + 1"
        head = f"INSERT INTO {table} ({columns}) VALUES ({marks})"
        return (f"{head} ON DUPLICATE KEY UPDATE {updates}" if dialect == "mysql" else f"{head} ON CONFLICT ({conflict}) DO UPDATE SET {updates}"), extra

    async def _set(self, value: Value) -> None:
        connection = self._connection()
        sql, extra = self._upsert("pulse_values", "", self._dialect(connection), {"timestamp": value.timestamp, "value": value.value})
        await connection.execute(sql, [value.timestamp, value.type, value.key, key_hash(value.key), value.value, *extra])

    # -- maintenance ---------------------------------------------------------------------------------------------------------------------
    async def trim(self, keep_seconds: int, now: float | None = None) -> int:
        """Delete raw rows and buckets older than the retention period; buckets of a period are kept for one full period."""
        now = int(now if now is not None else time.time())
        removed = await self._table("pulse_entries").where("timestamp", "<=", now - keep_seconds).delete()
        removed += await self._table("pulse_values").where("timestamp", "<=", now - keep_seconds).delete()
        for period in PERIODS:
            removed += await self._table("pulse_aggregates").where("period", period).where("bucket", "<=", now - period * 60).delete()
        return int(removed or 0)

    async def purge(self) -> None:
        for table in ("pulse_aggregates", "pulse_entries", "pulse_values"):
            await self._table(table).where("id", ">", 0).delete()

    # -- reading -------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _window(interval: int, now: float | None) -> tuple[int, int, int]:
        period = period_for(interval)
        now = int(now if now is not None else time.time())
        start = now - interval * 60
        return period, start - start % period, now

    async def aggregate(self, type_: str, aggregates: list[str] | str, interval: int = 60, order_by: str | None = None, direction: str = "desc", limit: int = 101,
                        now: float | None = None) -> list[dict[str, Any]]:
        """One row per key with the requested aggregates over the last ``interval`` minutes, e.g. ``aggregate("slow_request", ["count", "max"], 60, "count")``."""
        names = [aggregates] if isinstance(aggregates, str) else list(aggregates)
        period, first, _ = self._window(interval, now)
        rows = await self._connection().fetch_all(
            "SELECT entry_key, key_hash, aggregate, value, count FROM pulse_aggregates WHERE period = ? AND type = ? AND bucket >= ?", [period, type_, first])
        merged: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = merged.setdefault(row["key_hash"], {"key": row["entry_key"], "_parts": {}})
            item["_parts"].setdefault(row["aggregate"], []).append((float(row["value"]), int(row["count"] or 0)))
        out = []
        for item in merged.values():
            parts, result = item["_parts"], {"key": item["key"]}
            for name in names:
                values = parts.get(name)
                if values is None:
                    result[name] = None
                elif name in ("count", "sum"):
                    result[name] = sum(v for v, _ in values)
                elif name == "min":
                    result[name] = min(v for v, _ in values)
                elif name == "max":
                    result[name] = max(v for v, _ in values)
                else:
                    total = sum(c for _, c in values)
                    result[name] = sum(v * c for v, c in values) / total if total else None
            out.append(result)
        order, sign = order_by or names[0], -1 if direction == "desc" else 1
        out.sort(key=lambda r: (r.get(order) is None, sign * (r.get(order) or 0)))                    # missing values last, whichever the direction
        return out[:limit]

    async def aggregate_total(self, type_: str | list[str], aggregate: str = "count", interval: int = 60, now: float | None = None) -> float:
        """A single number across every key of the given type(s)."""
        types = [type_] if isinstance(type_, str) else list(type_)
        period, first, _ = self._window(interval, now)
        total = 0.0
        for t in types:
            rows = await self._connection().fetch_all("SELECT value FROM pulse_aggregates WHERE period = ? AND type = ? AND aggregate = ? AND bucket >= ?", [period, t, aggregate, first])
            total += sum(float(r["value"]) for r in rows)
        return total

    async def series(self, types: str | list[str], aggregate: str = "count", interval: int = 60, key: str | None = None, now: float | None = None) -> dict[str, list[dict[str, Any]]]:
        """Chart data: for each type a list of ``{"bucket": unix time, "value": n}`` covering the window, with empty buckets filled with zero."""
        names = [types] if isinstance(types, str) else list(types)
        period, first, end = self._window(interval, now)
        digest = key_hash(key) if key is not None else None
        out: dict[str, list[dict[str, Any]]] = {}
        for name in names:
            sql, bindings = "SELECT bucket, value, count FROM pulse_aggregates WHERE period = ? AND type = ? AND aggregate = ? AND bucket >= ?", [period, name, aggregate, first]
            if digest is not None:
                sql, bindings = sql + " AND key_hash = ?", [*bindings, digest]
            by_bucket: dict[int, list[tuple[float, int]]] = {}
            for row in await self._connection().fetch_all(sql, bindings):
                by_bucket.setdefault(int(row["bucket"]), []).append((float(row["value"]), int(row["count"] or 1)))
            points = []
            for bucket in range(first, end + 1, period):
                parts = by_bucket.get(bucket, [])
                if aggregate == "max":
                    value = max((v for v, _ in parts), default=0.0)
                elif aggregate == "min":
                    value = min((v for v, _ in parts), default=0.0)
                elif aggregate == "avg":
                    total = sum(c for _, c in parts)
                    value = sum(v * c for v, c in parts) / total if total else 0.0
                else:
                    value = sum(v for v, _ in parts)
                points.append({"bucket": bucket, "value": value})
            out[name] = points
        return out

    async def values(self, type_: str, keys: list[str] | None = None) -> list[dict[str, Any]]:
        query = self._table("pulse_values").where("type", type_)
        if keys is not None:
            if not keys:
                return []
            query = query.where_in("entry_key", keys)
        return [{"key": r["entry_key"], "timestamp": int(r["timestamp"]), "value": json.loads(r["value"]) if str(r["value"])[:1] in "[{" else r["value"]} for r in await query.get()]

    async def entries(self, type_: str, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self._table("pulse_entries").where("type", type_).order_by("id", "desc").limit(limit).get()
        return [{"timestamp": int(r["timestamp"]), "key": r["entry_key"], "value": r["value"]} for r in rows]
