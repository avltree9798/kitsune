"""The remaining Laravel validation rules: conditional presence, exclusion, files and images, formats and dates."""

from __future__ import annotations

import asyncio
import importlib.resources
import mimetypes
import os
import re
import socket
import unicodedata
import zoneinfo
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse

from starlette.datastructures import UploadFile

from kitsune.validation import rules as R
from kitsune.validation.rules import MISSING, rule
from kitsune.validation.sniff import IMAGE_MIMES, image_size, sniff_mime

# Rules that drop the attribute from ``validated()`` instead of failing. The validator consults this table.
EXCLUDERS: dict[str, Any] = {}


def _matches(other: Any, values: list[str]) -> bool:
    """Laravel compares loosely and case-insensitively on the string form (so ``true`` matches ``"true"``)."""
    if other is MISSING:
        return False
    return any(str(other).lower() == str(x).lower() for x in values)


def _filled(v: Any) -> bool:
    return R._is_filled(v)


def _extension(upload: UploadFile) -> str:
    """Lower-case extension of the client-supplied file name, without the dot."""
    return os.path.splitext(os.path.basename((upload.filename or "").replace("\\", "/")))[1].lstrip(".").lower()


def _read(upload: UploadFile) -> bytes:
    upload.file.seek(0)
    data = upload.file.read()
    upload.file.seek(0)
    return data


# -- accepted_if / declined_if ------------------------------------------------------------------------------
@rule("accepted_if", implicit=True)
def accepted_if(v, attr, value, p):
    return R.accepted(v, attr, value, p) if _matches(v.get_value(p[0]), p[1:]) else True


@rule("declined_if", implicit=True)
def declined_if(v, attr, value, p):
    return R.declined(v, attr, value, p) if _matches(v.get_value(p[0]), p[1:]) else True


@rule("required_if_accepted", implicit=True)
def required_if_accepted(v, attr, value, p):
    return _filled(value) if R.accepted(v, p[0], v.get_value(p[0]), []) and v.get_value(p[0]) is not MISSING else True


@rule("required_if_declined", implicit=True)
def required_if_declined(v, attr, value, p):
    return _filled(value) if R.declined(v, p[0], v.get_value(p[0]), []) and v.get_value(p[0]) is not MISSING else True


# -- missing / present / prohibited families ---------------------------------------------------------------------
@rule("missing", implicit=True)
def missing(v, attr, value, p):
    return value is MISSING


@rule("missing_if", implicit=True)
def missing_if(v, attr, value, p):
    return value is MISSING if _matches(v.get_value(p[0]), p[1:]) else True


@rule("missing_unless", implicit=True)
def missing_unless(v, attr, value, p):
    return True if _matches(v.get_value(p[0]), p[1:]) else value is MISSING


@rule("missing_with", implicit=True)
def missing_with(v, attr, value, p):
    return value is MISSING if any(v.get_value(f) is not MISSING for f in p) else True


@rule("missing_with_all", implicit=True)
def missing_with_all(v, attr, value, p):
    return value is MISSING if all(v.get_value(f) is not MISSING for f in p) else True


@rule("present_if", implicit=True)
def present_if(v, attr, value, p):
    return value is not MISSING if _matches(v.get_value(p[0]), p[1:]) else True


@rule("present_unless", implicit=True)
def present_unless(v, attr, value, p):
    return True if _matches(v.get_value(p[0]), p[1:]) else value is not MISSING


@rule("present_with", implicit=True)
def present_with(v, attr, value, p):
    return value is not MISSING if any(v.get_value(f) is not MISSING for f in p) else True


@rule("present_with_all", implicit=True)
def present_with_all(v, attr, value, p):
    return value is not MISSING if all(v.get_value(f) is not MISSING for f in p) else True


@rule("prohibited_if", implicit=True)
def prohibited_if(v, attr, value, p):
    return not _filled(value) if _matches(v.get_value(p[0]), p[1:]) else True


@rule("prohibited_unless", implicit=True)
def prohibited_unless(v, attr, value, p):
    return True if _matches(v.get_value(p[0]), p[1:]) else not _filled(value)


@rule("prohibited_if_accepted", implicit=True)
def prohibited_if_accepted(v, attr, value, p):
    other = v.get_value(p[0])
    return not _filled(value) if other is not MISSING and R.accepted(v, p[0], other, []) else True


@rule("prohibited_if_declined", implicit=True)
def prohibited_if_declined(v, attr, value, p):
    other = v.get_value(p[0])
    return not _filled(value) if other is not MISSING and R.declined(v, p[0], other, []) else True


@rule("prohibits")
def prohibits(v, attr, value, p):
    return not any(_filled(v.get_value(f)) for f in p)


# -- exclude family (consulted by the validator; they never fail) -------------------------------------------------
def _excluder(name, fn):
    EXCLUDERS[name] = fn
    R.RULES[name] = lambda v, attr, value, p: True
    R.IMPLICIT.add(name)


_excluder("exclude", lambda v, attr, p: True)
_excluder("exclude_if", lambda v, attr, p: _matches(v.get_value(p[0]), p[1:]))
_excluder("exclude_unless", lambda v, attr, p: not _matches(v.get_value(p[0]), p[1:]))
_excluder("exclude_with", lambda v, attr, p: any(v.get_value(f) is not MISSING for f in p))
_excluder("exclude_without", lambda v, attr, p: any(v.get_value(f) is MISSING for f in p))


# -- strings -------------------------------------------------------------------------------------------------------
@rule("ascii")
def ascii_(v, attr, value, p):
    return isinstance(value, str) and value.isascii()


@rule("doesnt_start_with")
def doesnt_start_with(v, attr, value, p):
    return isinstance(value, str) and not any(value.startswith(x) for x in p)


@rule("doesnt_end_with")
def doesnt_end_with(v, attr, value, p):
    return isinstance(value, str) and not any(value.endswith(x) for x in p)


@rule("encoding")
def encoding(v, attr, value, p):
    name = p[0] if p else "utf-8"
    try:
        if isinstance(value, bytes):
            value.decode(name)
        else:
            str(value).encode(name)
    except (UnicodeError, LookupError):
        return False
    return True


@rule("hex_color")
def hex_color(v, attr, value, p):
    return isinstance(value, str) and re.fullmatch(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})", value) is not None


@rule("mac")
def mac(v, attr, value, p):
    s = str(value)
    return re.fullmatch(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}|(?:[0-9A-Fa-f]{4}\.){2}[0-9A-Fa-f]{4}", s) is not None


R.RULES["mac_address"] = mac


@rule("ulid")
def ulid(v, attr, value, p):
    return isinstance(value, str) and re.fullmatch(r"[0-7][0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{25}", value) is not None


@rule("timezone")
def timezone(v, attr, value, p):
    if not isinstance(value, str):
        return False
    zones = zoneinfo.available_timezones() | {"UTC"}
    if not p or p[0].lower() == "all":
        return value in zones
    if p[0].lower() == "per_country":
        return value in _country_zones(p[1].upper() if len(p) > 1 else "")
    prefix = p[0].rstrip("/") + "/"
    return value in zones and value.startswith(prefix)


def _country_zones(code: str) -> set[str]:
    """Zones for an ISO country code, read from tzdata's ``zone.tab``."""
    text = None
    for base in zoneinfo.TZPATH:
        try:
            with open(f"{base}/zone.tab", encoding="utf-8") as fh:
                text = fh.read()
            break
        except OSError:
            continue
    if text is None:
        try:
            text = (importlib.resources.files("tzdata.zoneinfo") / "zone.tab").read_text(encoding="utf-8")
        except (ModuleNotFoundError, FileNotFoundError):
            raise RuntimeError("The timezone per_country option needs tzdata's zone.tab (install the 'tzdata' package).")
    return {cols[2] for line in text.splitlines() if not line.startswith("#") and len(cols := line.split("\t")) >= 3 and cols[0] == code}


# -- numbers -----------------------------------------------------------------------------------------------------------
@rule("decimal")
def decimal_(v, attr, value, p):
    if not R.is_numeric(value):
        return False
    try:
        places = max(0, -Decimal(str(value).strip()).as_tuple().exponent)  # type: ignore[operator]
    except InvalidOperation:  # pragma: no cover - is_numeric already rejected these
        return False
    lo = int(p[0])
    return places == lo if len(p) < 2 else lo <= places <= int(p[1])


@rule("multiple_of")
def multiple_of(v, attr, value, p):
    if not R.is_numeric(value):
        return False
    base = Decimal(str(p[0]))
    number = Decimal(str(value).strip())
    return number == 0 if base == 0 else number % base == 0


@rule("max_digits")
def max_digits(v, attr, value, p):
    s = str(value)
    return s.isdigit() and len(s) <= int(p[0])


@rule("min_digits")
def min_digits(v, attr, value, p):
    s = str(value)
    return s.isdigit() and len(s) >= int(p[0])


# -- dates ---------------------------------------------------------------------------------------------------------------
@rule("date_equals")
def date_equals(v, attr, value, p):
    left = R.to_datetime(value)
    other = v.get_value(p[0])
    right = R.to_datetime(other if other is not MISSING else p[0])
    return left is not None and right is not None and left == right


# -- arrays --------------------------------------------------------------------------------------------------------------
@rule("list")
def list_(v, attr, value, p):
    return isinstance(value, list)


@rule("contains")
def contains(v, attr, value, p):
    return isinstance(value, list) and all(x in [str(i) for i in value] for x in p)


@rule("doesnt_contain")
def doesnt_contain(v, attr, value, p):
    return isinstance(value, list) and not any(x in [str(i) for i in value] for x in p)


@rule("in_array")
def in_array(v, attr, value, p):
    target = p[0]
    if target.endswith(".*"):
        container = v.get_value(target[:-2])
        pool = list(container.values()) if isinstance(container, dict) else container
    else:
        pool = v.get_value(target)
    return isinstance(pool, list) and str(value) in [str(x) for x in pool]


@rule("in_array_keys")
def in_array_keys(v, attr, value, p):
    return isinstance(value, dict) and any(k in value for k in p)


@rule("required_array_keys")
def required_array_keys(v, attr, value, p):
    return isinstance(value, dict) and all(k in value for k in p)


# -- files and images -----------------------------------------------------------------------------------------------------
def _extensions_for(mime: str) -> set[str]:
    exts = {e.lstrip(".").lower() for e in mimetypes.guess_all_extensions(mime)}
    exts |= {"jpeg": {"jpg", "jpeg", "jpe"}, "plain": {"txt", "text", "log", "csv"}}.get(mime.split("/")[-1], set())
    return exts


@rule("mimes")
def mimes(v, attr, value, p):
    """Allowed extensions, judged from the file's *contents* (the client-sent name and type are ignored)."""
    if not isinstance(value, UploadFile) or not value.filename:
        return False
    return bool(_extensions_for(sniff_mime(_read(value))) & {x.lower().lstrip(".") for x in p})


@rule("mimetypes")
def mimetypes_(v, attr, value, p):
    if not isinstance(value, UploadFile) or not value.filename:
        return False
    actual = sniff_mime(_read(value))
    return any(actual == m or (m.endswith("/*") and actual.startswith(m[:-1])) for m in p)


@rule("extensions")
def extensions(v, attr, value, p):
    """Allowed extensions of the client-supplied file *name* (Laravel's ``extensions``; use ``mimes`` for content checks)."""
    return isinstance(value, UploadFile) and _extension(value) in {x.lower().lstrip(".") for x in p}


@rule("image")
def image(v, attr, value, p):
    if not isinstance(value, UploadFile) or not value.filename:
        return False
    mime = sniff_mime(_read(value))
    return mime in IMAGE_MIMES or (mime == "image/svg+xml" and "allow_svg" in p)


@rule("dimensions")
def dimensions(v, attr, value, p):
    if not isinstance(value, UploadFile):
        return False
    size = image_size(_read(value))
    if size is None:
        return False
    w, h = size
    cons = dict(x.split("=", 1) for x in p if "=" in x)
    checks = {
        "min_width": lambda n: w >= int(n), "max_width": lambda n: w <= int(n),
        "min_height": lambda n: h >= int(n), "max_height": lambda n: h <= int(n),
        "width": lambda n: w == int(n), "height": lambda n: h == int(n),
        "ratio": lambda n: abs(w / h - _ratio(n)) <= 1 / (max(w, h) + 1) if h else False,
    }
    return all(checks[k](n) for k, n in cons.items() if k in checks)


def _ratio(text: str) -> float:
    if "/" in text:
        a, b = text.split("/", 1)
        return float(a) / float(b)
    return float(text)


# -- network ----------------------------------------------------------------------------------------------------------------
@rule("active_url")
async def active_url(v, attr, value, p):
    if not isinstance(value, str):
        return False
    host = urlparse(value).hostname
    if not host:
        return False
    try:
        await asyncio.to_thread(socket.getaddrinfo, host, None)
    except OSError:
        return False
    return True


@rule("current_password")
async def current_password(v, attr, value, p):
    user = await v.app.make("auth").guard(p[0] if p else None).user()
    return user is not None and v.app.make("hash").check(str(value), user.get_auth_password())


# -- email options (``email:rfc,dns,spoof``) ---------------------------------------------------------------------------------------
_scripts_cache: dict[str, str] = {}


def _script(ch: str) -> str:
    if ch not in _scripts_cache:
        _scripts_cache[ch] = unicodedata.name(ch, "UNKNOWN").split(" ")[0]
    return _scripts_cache[ch]


def _spoofing(domain: str) -> bool:
    """True if the domain mixes scripts (e.g. a Cyrillic ``а`` inside a Latin domain), the usual homograph trick."""
    return len({_script(c) for c in domain if c.isalpha()}) > 1


@rule("email")
async def email(v, attr, value, p):
    if not isinstance(value, str) or len(value) > 254:
        return False
    options = {x.lower() for x in p}
    pattern = R._EMAIL_UNICODE if "filter_unicode" in options else R._EMAIL
    if not pattern.match(value) or ".." in value:
        return False
    domain = value.rsplit("@", 1)[1]
    if "spoof" in options and _spoofing(domain):
        return False
    if "dns" in options:
        try:
            await asyncio.to_thread(socket.getaddrinfo, domain.encode("idna").decode(), None)
        except (OSError, UnicodeError):
            return False
    return True


# -- stricter variants of earlier rules --------------------------------------------------------------------------------------------------
def _alpha_family(base, ascii_pattern):
    def fn(v, attr, value, p):
        if "ascii" in p:
            return isinstance(value, (str, int)) and re.fullmatch(ascii_pattern, str(value)) is not None
        return base(v, attr, value, [])
    return fn


R.RULES["alpha"] = _alpha_family(R.alpha, r"[A-Za-z]+")
R.RULES["alpha_num"] = _alpha_family(R.alpha_num, r"[A-Za-z0-9]+")
R.RULES["alpha_dash"] = _alpha_family(R.alpha_dash, r"[A-Za-z0-9_-]+")
_boolean = R.boolean
R.RULES["boolean"] = lambda v, attr, value, p: isinstance(value, bool) if "strict" in p else _boolean(v, attr, value, p)
