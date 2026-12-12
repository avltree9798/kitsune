"""``Number``: formatting helpers (Laravel's ``Number``)."""

from __future__ import annotations

import math
from typing import Any


class Number:
    @staticmethod
    def format(value: float, precision: int | None = None, max_precision: int | None = None) -> str:
        if max_precision is not None:
            text = f"{value:,.{max_precision}f}".rstrip("0").rstrip(".")
            return text
        return f"{value:,.{precision or 0}f}"

    @staticmethod
    def percentage(value: float, precision: int = 0, max_precision: int | None = None) -> str:
        return Number.format(value, precision, max_precision) + "%"

    @staticmethod
    def currency(value: float, in_: str = "USD", precision: int = 2) -> str:
        symbols = {"USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹", "KRW": "₩", "CNY": "¥", "AUD": "A$", "CAD": "C$", "CHF": "CHF ", "IDR": "Rp "}
        code = in_.upper()
        digits = 0 if code in ("JPY", "KRW", "IDR") and precision == 2 else precision
        body = f"{abs(value):,.{digits}f}"
        return f"{'-' if value < 0 else ''}{symbols.get(code, code + ' ')}{body}"

    @staticmethod
    def file_size(num_bytes: float, precision: int = 0, max_precision: int | None = None) -> str:
        units = ["B", "KB", "MB", "GB", "TB", "PB"]
        i = 0
        size = float(num_bytes)
        while abs(size) >= 1024 and i < len(units) - 1:
            size /= 1024
            i += 1
        return f"{Number.format(size, precision, max_precision)} {units[i]}"

    @staticmethod
    def abbreviate(value: float, precision: int = 0, max_precision: int | None = None) -> str:
        units = [(10**12, "T"), (10**9, "B"), (10**6, "M"), (10**3, "K")]
        sign = "-" if value < 0 else ""
        v = abs(value)
        for size, suffix in units:
            if v >= size:
                return sign + Number.format(v / size, precision, max_precision) + suffix
        return sign + Number.format(v, precision, max_precision)

    @staticmethod
    def for_humans(value: float, precision: int = 0, max_precision: int | None = None) -> str:
        units = [(10**12, " trillion"), (10**9, " billion"), (10**6, " million"), (10**3, " thousand")]
        sign = "-" if value < 0 else ""
        v = abs(value)
        for size, name in units:
            if v >= size:
                return sign + Number.format(v / size, precision, max_precision) + name
        return sign + Number.format(v, precision, max_precision)

    @staticmethod
    def ordinal(value: int) -> str:
        n = abs(int(value))
        suffix = "th" if 11 <= n % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{value}{suffix}"

    @staticmethod
    def clamp(value: float, minimum: float, maximum: float) -> float:
        return max(minimum, min(maximum, value))

    @staticmethod
    def pairs(total: int, per: int, offset: int = 1) -> list[list[int]]:
        out, start = [], 0
        while start < total:
            end = min(start + per, total)
            out.append([start + (offset if start else 0), end])
            start = end
        return out

    @staticmethod
    def trim(value: float) -> float | int:
        return int(value) if float(value).is_integer() else value
