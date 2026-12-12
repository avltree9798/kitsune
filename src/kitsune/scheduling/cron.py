"""Cron expressions: ``minute hour day-of-month month day-of-week`` with lists, ranges, steps and names."""

from __future__ import annotations

import datetime as _dt

_MONTHS = {n: i for i, n in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_DAYS = {n: i for i, n in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}
_FIELDS = [("minute", 0, 59, {}), ("hour", 0, 23, {}), ("day", 1, 31, {}), ("month", 1, 12, _MONTHS), ("weekday", 0, 7, _DAYS)]


class CronError(ValueError):
    pass


def _number(text: str, names: dict[str, int], lo: int, hi: int, field: str) -> int:
    t = text.lower()
    if t in names:
        return names[t]
    if not t.isdigit():
        raise CronError(f"Invalid {field} value [{text}].")
    value = int(t)
    if not lo <= value <= hi:
        raise CronError(f"The {field} value [{value}] must be between {lo} and {hi}.")
    return value


def _parse_field(expr: str, field: str, lo: int, hi: int, names: dict[str, int]) -> set[int]:
    values: set[int] = set()
    for item in expr.split(","):
        if not item:
            raise CronError(f"Empty list item in the {field} field.")
        base, slash, step_text = item.partition("/")
        step = 1
        if slash:
            if not step_text.isdigit() or int(step_text) < 1:
                raise CronError(f"Invalid step [{step_text}] in the {field} field.")
            step = int(step_text)
        top = 6 if field == "weekday" else hi            # `*` for weekdays means 0-6 (7 is only an alias of Sunday)
        if base in ("*", "?"):
            start, end = lo, top
        elif "-" in base:
            a, _, b = base.partition("-")
            start, end = _number(a, names, lo, hi, field), _number(b, names, lo, hi, field)
            if start > end:
                raise CronError(f"The {field} range [{base}] is reversed.")
        else:
            start = _number(base, names, lo, hi, field)
            end = top if slash else start                # "5/15" means "from 5, every 15"
        values.update(range(start, end + 1, step))
    if field == "weekday" and 7 in values:               # weekday 7 is an alias of Sunday (0); no other field has this alias
        values.discard(7)
        values.add(0)
    return values


class CronExpression:
    def __init__(self, expression: str) -> None:
        parts = expression.split()
        if len(parts) != 5:
            raise CronError(f"A cron expression needs 5 fields, got {len(parts)}: [{expression}].")
        self.expression = " ".join(parts)
        self.minutes, self.hours, self.days, self.months, self.weekdays = (
            _parse_field(part, name, lo, hi, names) for part, (name, lo, hi, names) in zip(parts, _FIELDS)
        )
        self.day_is_star, self.weekday_is_star = parts[2].startswith(("*", "?")), parts[4].startswith(("*", "?"))

    def _day_matches(self, when: _dt.datetime) -> bool:
        day_ok = when.day in self.days
        weekday_ok = (when.weekday() + 1) % 7 in self.weekdays          # Python: Monday=0; cron: Sunday=0
        if not self.day_is_star and not self.weekday_is_star:
            return day_ok or weekday_ok                                # vixie cron: when both are restricted, either may match
        return day_ok and weekday_ok

    def matches(self, when: _dt.datetime) -> bool:
        return (when.minute in self.minutes and when.hour in self.hours and when.month in self.months and self._day_matches(when))

    def next_run(self, after: _dt.datetime, limit_days: int = 366 * 8) -> _dt.datetime | None:
        """The next matching minute strictly after ``after`` (skips whole months/days/hours for speed)."""
        t = after.replace(second=0, microsecond=0) + _dt.timedelta(minutes=1)
        end = t + _dt.timedelta(days=limit_days)
        while t < end:
            if t.month not in self.months:
                t = (t.replace(day=1, hour=0, minute=0) + _dt.timedelta(days=32)).replace(day=1)
            elif not self._day_matches(t):
                t = t.replace(hour=0, minute=0) + _dt.timedelta(days=1)
            elif t.hour not in self.hours:
                t = t.replace(minute=0) + _dt.timedelta(hours=1)
            elif t.minute not in self.minutes:
                t += _dt.timedelta(minutes=1)
            else:
                return t
        return None
