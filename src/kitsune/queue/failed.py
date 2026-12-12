"""Failed-job storage (``failed_jobs`` table, see ``shokunin queue:failed-table``)."""

from __future__ import annotations

import datetime as _dt
import json
import traceback
import uuid
from typing import Any


class FailedJobProvider:
    def __init__(self, db: Any, table: str = "failed_jobs", connection: str | None = None) -> None:
        self.db, self.table, self.connection = db, table, connection

    def _q(self) -> Any:
        return self.db.table(self.table, self.connection)

    async def log(self, connection: str, queue: str, payload: dict[str, Any], exception: BaseException) -> str:
        uid = uuid.uuid4().hex
        await self._q().insert({
            "uuid": uid, "connection": connection, "queue": queue, "payload": json.dumps(payload),
            "exception": "".join(traceback.format_exception(type(exception), exception, exception.__traceback__))[-60000:],
            "failed_at": _dt.datetime.now().replace(microsecond=0),
        })
        return uid

    async def all(self) -> list[dict[str, Any]]:
        return list(await self._q().order_by("id").get())

    async def find(self, uid: str) -> dict[str, Any] | None:
        return await self._q().where("uuid", uid).first()

    async def forget(self, uid: str) -> bool:
        return await self._q().where("uuid", uid).delete() > 0

    async def flush(self) -> None:
        await self._q().delete_all()

    async def count(self) -> int:
        return await self._q().count()
