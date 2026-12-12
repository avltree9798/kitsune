"""Pagination (Laravel's paginators): length-aware, simple and cursor; JSON in Laravel's shape; HTML links that are escaped."""

from __future__ import annotations

import base64
import html
import json
import math
from typing import Any, Iterator
from urllib.parse import urlencode

from markupsafe import Markup


def _page_from(request: Any, page_name: str) -> int:
    raw = request.input(page_name, 1) if request is not None else 1
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


def _context(request: Any) -> tuple[str, dict[str, Any]]:
    if request is None:
        return "", {}
    return request.url_without_query(), {k: v for k, v in request.query_params.items()}


class _Base:
    def __init__(self, items: Any, per_page: int, current_page: int, path: str, query: dict[str, Any], page_name: str) -> None:
        self.items = list(items)
        self.per_page, self.current_page, self.path, self.query, self.page_name = per_page, current_page, path, dict(query), page_name

    def url(self, page: int) -> str:
        params = {**{k: v for k, v in self.query.items() if k != self.page_name}, self.page_name: max(1, page)}
        return f"{self.path}?{urlencode(params, doseq=True)}"

    def append(self, **query: Any) -> "_Base":
        self.query.update(query)
        return self

    def __iter__(self) -> Iterator[Any]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def __getitem__(self, i: int) -> Any:
        return self.items[i]

    def on_first_page(self) -> bool:
        return self.current_page <= 1

    def previous_page_url(self) -> str | None:
        return None if self.on_first_page() else self.url(self.current_page - 1)

    def __json__(self) -> dict[str, Any]:
        return self.to_dict()

    def to_dict(self) -> dict[str, Any]:  # pragma: no cover - overridden
        raise NotImplementedError


class LengthAwarePaginator(_Base):
    def __init__(self, items: Any, total: int, per_page: int, current_page: int = 1, path: str = "", query: dict[str, Any] | None = None, page_name: str = "page") -> None:
        super().__init__(items, per_page, current_page, path, query or {}, page_name)
        self.total = total

    @property
    def last_page(self) -> int:
        return max(1, math.ceil(self.total / self.per_page)) if self.per_page else 1

    @property
    def first_item(self) -> int | None:
        return (self.current_page - 1) * self.per_page + 1 if self.items else None

    @property
    def last_item(self) -> int | None:
        return self.first_item + len(self.items) - 1 if self.items else None  # type: ignore[operator]

    def has_more_pages(self) -> bool:
        return self.current_page < self.last_page

    def next_page_url(self) -> str | None:
        return self.url(self.current_page + 1) if self.has_more_pages() else None

    def _window(self, on_each_side: int = 3) -> list[int | None]:
        last, cur = self.last_page, self.current_page
        if last <= on_each_side * 2 + 6:
            return list(range(1, last + 1))
        lo, hi = max(2, cur - on_each_side), min(last - 1, cur + on_each_side)
        pages: list[int | None] = [1]
        pages += [None] if lo > 2 else []
        pages += list(range(lo, hi + 1))
        pages += [None] if hi < last - 1 else []
        return pages + [last]

    def link_items(self) -> list[dict[str, Any]]:
        items = [{"url": self.previous_page_url(), "label": "&laquo; Previous", "active": False}]
        for p in self._window():
            items.append({"url": None, "label": "...", "active": False} if p is None else {"url": self.url(p), "label": str(p), "active": p == self.current_page})
        items.append({"url": self.next_page_url(), "label": "Next &raquo;", "active": False})
        return items

    def links(self) -> Markup:
        """An accessible ``<nav>``; every URL and label is escaped (page URLs echo user-supplied query strings)."""
        if self.last_page <= 1:
            return Markup("")
        parts = ['<nav role="navigation" aria-label="Pagination Navigation"><ul class="pagination">']
        for item in self.link_items():
            label = item["label"]
            if item["url"] is None:
                parts.append(f'<li class="disabled"><span>{label}</span></li>')
            elif item["active"]:
                parts.append(f'<li class="active" aria-current="page"><span>{html.escape(label)}</span></li>')
            else:
                parts.append(f'<li><a href="{html.escape(item["url"])}">{label if "&" in label else html.escape(label)}</a></li>')
        parts.append("</ul></nav>")
        return Markup("".join(parts))

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_page": self.current_page, "data": self.items, "first_page_url": self.url(1), "from": self.first_item,
            "last_page": self.last_page, "last_page_url": self.url(self.last_page), "links": self.link_items(),
            "next_page_url": self.next_page_url(), "path": self.path, "per_page": self.per_page, "prev_page_url": self.previous_page_url(),
            "to": self.last_item, "total": self.total,
        }


class SimplePaginator(_Base):
    """No ``COUNT`` query: fetches one extra row to learn whether there is a next page."""

    def __init__(self, items: Any, per_page: int, current_page: int = 1, path: str = "", query: dict[str, Any] | None = None, page_name: str = "page") -> None:
        rows = list(items)
        self._more = len(rows) > per_page
        super().__init__(rows[:per_page], per_page, current_page, path, query or {}, page_name)

    def has_more_pages(self) -> bool:
        return self._more

    def next_page_url(self) -> str | None:
        return self.url(self.current_page + 1) if self._more else None

    def to_dict(self) -> dict[str, Any]:
        return {"current_page": self.current_page, "data": self.items, "first_page_url": self.url(1), "from": (self.current_page - 1) * self.per_page + 1 if self.items else None,
                "next_page_url": self.next_page_url(), "path": self.path, "per_page": self.per_page, "prev_page_url": self.previous_page_url(),
                "to": (self.current_page - 1) * self.per_page + len(self.items) if self.items else None}


class CursorPaginator:
    """Keyset pagination: stable under inserts, no OFFSET cost. Cursors are opaque base64 JSON."""

    def __init__(self, items: Any, per_page: int, column: str, path: str, query: dict[str, Any], cursor: dict[str, Any] | None, has_more: bool, forward: bool = True) -> None:
        self.items, self.per_page, self.column, self.path, self.query = list(items), per_page, column, path, query
        self._cursor, self._more, self._forward = cursor, has_more, forward

    @staticmethod
    def encode(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    @staticmethod
    def decode(raw: str | None) -> dict[str, Any] | None:
        if not raw or len(raw) > 500:
            return None
        try:
            data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        except (ValueError, UnicodeError):
            return None
        value = data.get("value") if isinstance(data, dict) else None
        return data if isinstance(data, dict) and isinstance(value, (int, float, str)) and data.get("dir") in ("next", "prev") else None

    def _url(self, cursor: str | None) -> str | None:
        if cursor is None:
            return None
        return f"{self.path}?{urlencode({**{k: v for k, v in self.query.items() if k != 'cursor'}, 'cursor': cursor})}"

    def _value(self, row: Any) -> Any:
        return row[self.column] if isinstance(row, dict) else getattr(row, self.column)

    def next_cursor(self) -> str | None:
        if not self.items or not (self._more if self._forward else True):
            return None
        return self.encode({"value": self._value(self.items[-1]), "dir": "next"})

    def prev_cursor(self) -> str | None:
        if not self.items or (self._cursor is None) or (not self._forward and not self._more):
            return None
        return self.encode({"value": self._value(self.items[0]), "dir": "prev"})

    def __iter__(self) -> Iterator[Any]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    def to_dict(self) -> dict[str, Any]:
        nxt, prv = self.next_cursor(), self.prev_cursor()
        return {"data": self.items, "path": self.path, "per_page": self.per_page, "next_cursor": nxt, "next_page_url": self._url(nxt),
                "prev_cursor": prv, "prev_page_url": self._url(prv)}

    def __json__(self) -> dict[str, Any]:
        return self.to_dict()


async def paginate(query: Any, per_page: int = 15, request: Any = None, page_name: str = "page", page: int | None = None) -> LengthAwarePaginator:
    """``await paginate(Post.where(...), 15, request)``; ``per_page`` is clamped to 1-1000 so a query string cannot ask for everything."""
    per_page = max(1, min(int(per_page), 1000))
    current = page or _page_from(request, page_name)
    path, params = _context(request)
    total = await query.clone().count()
    items = await query.clone().offset((current - 1) * per_page).limit(per_page).get()
    return LengthAwarePaginator(items, total, per_page, current, path, params, page_name)


async def simple_paginate(query: Any, per_page: int = 15, request: Any = None, page_name: str = "page", page: int | None = None) -> SimplePaginator:
    per_page = max(1, min(int(per_page), 1000))
    current = page or _page_from(request, page_name)
    path, params = _context(request)
    rows = await query.clone().offset((current - 1) * per_page).limit(per_page + 1).get()
    return SimplePaginator(rows, per_page, current, path, params, page_name)


async def cursor_paginate(query: Any, per_page: int = 15, request: Any = None, column: str = "id") -> CursorPaginator:
    """Keyset pagination ordered by ``column`` (must be unique and sortable)."""
    per_page = max(1, min(int(per_page), 1000))
    path, params = _context(request)
    cursor = CursorPaginator.decode(request.input("cursor") if request is not None else None)
    forward = cursor is None or cursor["dir"] == "next"
    q = query.clone()
    if cursor is not None:
        q = q.where(column, ">" if forward else "<", cursor["value"])
    rows = list(await q.order_by(column, "asc" if forward else "desc").limit(per_page + 1).get())
    more = len(rows) > per_page
    rows = rows[:per_page]
    if not forward:
        rows.reverse()
    return CursorPaginator(rows, per_page, column, path, params, cursor, more, forward)
