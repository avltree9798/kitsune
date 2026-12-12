"""The rules added to reach parity with Laravel's 109: positive and negative cases for each, plus the machinery they need."""
import io
import struct
import zoneinfo

import pytest
from starlette.datastructures import UploadFile

from kitsune.validation import Rule, Validator
from kitsune.validation.rules import MISSING
from kitsune.validation.sniff import image_size, sniff_mime


async def run(data, rules, **kw):
    v = Validator(data, rules, **kw)
    return await v.passes(), v


# ---- tiny image builders -----------------------------------------------------------------------------------
def png(w, h):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00" + b"\0\0\0\0"


def gif(w, h):
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\0" * 8


def bmp(w, h):
    return b"BM" + b"\0" * 16 + struct.pack("<ii", w, h) + b"\0" * 8


def jpeg(w, h):
    return b"\xff\xd8" + b"\xff\xe0\x00\x04\x00\x00" + b"\xff\xc0\x00\x11\x08" + struct.pack(">HH", h, w) + b"\x03" + b"\0" * 9


def webp_x(w, h):
    return b"RIFF\0\0\0\0WEBPVP8X" + b"\x0a\0\0\0" + b"\0" * 4 + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")


def webp_l(w, h):
    # RIFF header (12) + "VP8L" (4) + chunk size (4), then the 0x2f signature at offset 20
    return b"RIFF\0\0\0\0WEBPVP8L" + b"\0" * 4 + b"\x2f" + ((w - 1) | ((h - 1) << 14)).to_bytes(4, "little") + b"\0" * 4


def webp_lossy(w, h):
    # chunk size (4) + frame tag (3), then the 9d 01 2a start code and 14-bit dimensions
    return b"RIFF\0\0\0\0WEBPVP8 " + b"\0" * 7 + b"\x9d\x01\x2a" + struct.pack("<HH", w, h)


def _up(data, name):
    return UploadFile(io.BytesIO(data), size=len(data), filename=name)


# ---- simple value rules: (rule, passing, failing) ---------------------------------------------------------------
CASES = [
    ("ascii", "plain", "café"), ("ascii", "abc", "naïve"), ("ascii", "ok", 5),
    ("hex_color", "#fff", "fff"), ("hex_color", "#A1B2C3", "#12345"), ("hex_color", "#A1B2C3FF", "#GGG"),
    ("mac", "aa:bb:cc:dd:ee:ff", "aa:bb:cc"), ("mac_address", "AA-BB-CC-DD-EE-FF", "zz:bb:cc:dd:ee:ff"), ("mac", "aabb.ccdd.eeff", "aabbccddeeff"),
    ("ulid", "01ARZ3NDEKTSV4RRFFQ69G5FAV", "01ARZ3NDEKTSV4RRFFQ69G5FAU"), ("ulid", "7ZZZZZZZZZZZZZZZZZZZZZZZZZ", "8ZZZZZZZZZZZZZZZZZZZZZZZZZ"),
    ("max_digits:3", "123", "1234"), ("max_digits:3", 12, "12a"), ("min_digits:3", "123", "12"),
    ("multiple_of:5", 10, 11), ("multiple_of:0.5", "2.5", "2.4"), ("multiple_of:0", 0, 3), ("multiple_of:3", 9, "x"),
    ("decimal:2", "9.99", "9.9"), ("decimal:2", "10.50", "10"), ("decimal:0", "10", "10.5"), ("decimal:1,3", "1.25", "1.2345"), ("decimal:2", "7.00", "abc"),
    ("doesnt_start_with:foo,bar", "baz", "foobar"), ("doesnt_end_with:z", "ab", "az"), ("doesnt_start_with:a", "b", 5),
    ("encoding:ascii", "abc", "café"), ("encoding:utf-8", "café", b"\xff\xfe"),
    ("list", [1, 2], {"a": 1}), ("list", [], "x"),
    ("contains:a,b", ["a", "b", "c"], ["a"]), ("contains:a", ["a"], "a"),
    ("doesnt_contain:a,b", ["c"], ["a", "c"]), ("doesnt_contain:a", ["x"], "a"),
    ("in_array_keys:a,b", {"b": 1}, {"c": 1}), ("in_array_keys:a", {"a": 1}, ["a"]),
    ("required_array_keys:a,b", {"a": 1, "b": 2}, {"a": 1}), ("required_array_keys:a", {"a": 1}, ["a"]),
    ("date_equals:2024-05-06", "2024-05-06", "2024-05-07"), ("date_equals:2024-05-06", "2024-05-06 00:00:00", "not a date"),
    ("timezone", "Europe/London", "Mars/Olympus"), ("timezone", "UTC", 5), ("timezone:Europe", "Europe/Paris", "Asia/Tokyo"),
    ("timezone:all", "Asia/Tokyo", "nope"), ("timezone:per_country,JP", "Asia/Tokyo", "Europe/Paris"),
    ("alpha:ascii", "abc", "abé"), ("alpha_num:ascii", "ab1", "ab-"), ("alpha_dash:ascii", "a_b-1", "a é"), ("alpha", "é", "1"),
    ("boolean:strict", True, "true"), ("boolean:strict", False, 1), ("boolean", "false", "no"),
]


@pytest.mark.parametrize("rule,good,bad", CASES, ids=[f"{r}:{g!r}" for r, g, _ in CASES])
async def test_value_rules(rule, good, bad):
    ok, v = await run({"f": good}, {"f": rule})
    assert ok, f"{rule} should accept {good!r}: {v.errors().to_dict()}"
    ok, v = await run({"f": bad}, {"f": rule})
    assert not ok and v.errors().first("f"), f"{rule} should reject {bad!r}"


# ---- conditional presence ------------------------------------------------------------------------------------------
async def test_accepted_if_and_declined_if():
    assert not (await run({"t": "x", "a": "no"}, {"a": "accepted_if:t,x"}))[0]
    assert (await run({"t": "x", "a": "yes"}, {"a": "accepted_if:t,x"}))[0]
    assert (await run({"t": "y", "a": "no"}, {"a": "accepted_if:t,x"}))[0]
    assert not (await run({"t": "x", "a": "yes"}, {"a": "declined_if:t,x"}))[0]
    assert (await run({"t": "x", "a": "off"}, {"a": "declined_if:t,x"}))[0]
    assert (await run({"a": "yes"}, {"a": "declined_if:t,x"}))[0]                       # other field absent


async def test_required_if_accepted_and_declined():
    assert not (await run({"t": "yes"}, {"c": "required_if_accepted:t"}))[0]
    assert (await run({"t": "yes", "c": "x"}, {"c": "required_if_accepted:t"}))[0]
    assert (await run({"t": "no"}, {"c": "required_if_accepted:t"}))[0] and (await run({}, {"c": "required_if_accepted:t"}))[0]
    assert not (await run({"t": "no"}, {"c": "required_if_declined:t"}))[0]
    assert (await run({"t": "yes"}, {"c": "required_if_declined:t"}))[0] and (await run({}, {"c": "required_if_declined:t"}))[0]


async def test_missing_family():
    assert (await run({}, {"f": "missing"}))[0] and not (await run({"f": None}, {"f": "missing"}))[0]
    assert not (await run({"t": "x", "f": 1}, {"f": "missing_if:t,x"}))[0] and (await run({"t": "y", "f": 1}, {"f": "missing_if:t,x"}))[0]
    assert (await run({"t": "x", "f": 1}, {"f": "missing_unless:t,x"}))[0] and not (await run({"t": "y", "f": 1}, {"f": "missing_unless:t,x"}))[0]
    assert not (await run({"a": 1, "f": 1}, {"f": "missing_with:a,b"}))[0] and (await run({"f": 1}, {"f": "missing_with:a,b"}))[0]
    assert not (await run({"a": 1, "b": 1, "f": 1}, {"f": "missing_with_all:a,b"}))[0] and (await run({"a": 1, "f": 1}, {"f": "missing_with_all:a,b"}))[0]


async def test_present_family():
    assert not (await run({"t": "x"}, {"f": "present_if:t,x"}))[0] and (await run({"t": "x", "f": ""}, {"f": "present_if:t,x"}))[0]
    assert (await run({"t": "y"}, {"f": "present_if:t,x"}))[0]
    assert (await run({"t": "x"}, {"f": "present_unless:t,x"}))[0] and not (await run({"t": "y"}, {"f": "present_unless:t,x"}))[0]
    assert not (await run({"a": 1}, {"f": "present_with:a,b"}))[0] and (await run({}, {"f": "present_with:a,b"}))[0]
    assert not (await run({"a": 1, "b": 1}, {"f": "present_with_all:a,b"}))[0] and (await run({"a": 1}, {"f": "present_with_all:a,b"}))[0]


async def test_prohibited_family_and_prohibits():
    assert not (await run({"t": "x", "f": "v"}, {"f": "prohibited_if:t,x"}))[0] and (await run({"t": "x", "f": ""}, {"f": "prohibited_if:t,x"}))[0]
    assert (await run({"t": "y", "f": "v"}, {"f": "prohibited_if:t,x"}))[0]
    assert (await run({"t": "x", "f": "v"}, {"f": "prohibited_unless:t,x"}))[0] and not (await run({"t": "y", "f": "v"}, {"f": "prohibited_unless:t,x"}))[0]
    assert not (await run({"t": "yes", "f": "v"}, {"f": "prohibited_if_accepted:t"}))[0] and (await run({"f": "v"}, {"f": "prohibited_if_accepted:t"}))[0]
    assert not (await run({"t": "no", "f": "v"}, {"f": "prohibited_if_declined:t"}))[0] and (await run({"t": "yes", "f": "v"}, {"f": "prohibited_if_declined:t"}))[0]
    assert not (await run({"f": "v", "o": "w"}, {"f": "prohibits:o"}))[0] and (await run({"f": "v", "o": ""}, {"f": "prohibits:o"}))[0]
    assert (await run({"o": "w"}, {"f": "prohibits:o"}))[0]


async def test_in_array():
    assert (await run({"f": "b", "list": ["a", "b"]}, {"f": "in_array:list"}))[0] and not (await run({"f": "z", "list": ["a"]}, {"f": "in_array:list"}))[0]
    assert (await run({"f": 2, "m": {"x": 1, "y": 2}}, {"f": "in_array:m.*"}))[0] and (await run({"f": 2, "m": [1, 2]}, {"f": "in_array:m.*"}))[0]
    assert not (await run({"f": 2}, {"f": "in_array:missing"}))[0]
    ok, v = await run({"f": "z", "list": ["a"]}, {"f": "in_array:list"})
    assert "list" in v.errors().first("f")


# ---- exclude family ---------------------------------------------------------------------------------------------------
async def test_exclude_rules_remove_attributes_from_validated_data_without_failing():
    data = {"a": "1", "b": "2", "t": "x"}
    v = Validator(data, {"a": "exclude|integer", "b": "integer", "t": "string"})
    assert await v.passes() and v.validated() == {"b": "2", "t": "x"}
    v = Validator({"a": "oops", "t": "x"}, {"a": "exclude_if:t,x|integer"})
    assert await v.passes() and v.validated() == {}                                          # excluded attributes are not validated
    assert not await Validator({"a": "oops", "t": "y"}, {"a": "exclude_if:t,x|integer"}).passes()
    v = Validator({"a": "oops", "t": "y"}, {"a": "exclude_unless:t,x|integer"})
    assert await v.passes() and v.validated() == {}
    assert not await Validator({"a": "oops", "t": "x"}, {"a": "exclude_unless:t,x|integer"}).passes()
    assert await Validator({"a": "oops", "o": 1}, {"a": "exclude_with:o|integer"}).passes()
    assert not await Validator({"a": "oops"}, {"a": "exclude_with:o|integer"}).passes()
    assert await Validator({"a": "oops"}, {"a": "exclude_without:o|integer"}).passes()
    assert not await Validator({"a": "oops", "o": 1}, {"a": "exclude_without:o|integer"}).passes()


async def test_fluent_exclude_if_prohibited_if_and_any_of():
    v = Validator({"a": "x"}, {"a": [Rule.exclude_if(True), "integer"]})
    assert await v.passes() and v.validated() == {}
    assert not await Validator({"a": "x"}, {"a": [Rule.exclude_if(False), "integer"]}).passes()
    assert await Validator({"a": "x"}, {"a": [Rule.exclude_if(lambda: True), "integer"]}).passes()

    async def later():
        return True

    assert await Validator({"a": "x"}, {"a": [Rule.exclude_if(later), "integer"]}).passes()
    assert not await Validator({"a": "v"}, {"a": [Rule.prohibited_if(True)]}).passes()
    assert await Validator({"a": ""}, {"a": [Rule.prohibited_if(True)]}).passes() and await Validator({}, {"a": [Rule.prohibited_if(True)]}).passes()
    assert await Validator({"a": "v"}, {"a": [Rule.prohibited_if(lambda: False)]}).passes()
    any_of = lambda data: Validator(data, {"u": ["required", Rule.any_of([["string", "email"], ["string", "alpha_dash", "min:6"]])]})  # noqa: E731
    assert await any_of({"u": "a@b.co"}).passes() and await any_of({"u": "long_name"}).passes()
    ok, v = await run({"u": "x y"}, {"u": [Rule.any_of([["email"], ["alpha_dash"]])]})
    assert not ok and "invalid" in v.errors().first("u")


# ---- files, images, content sniffing ----------------------------------------------------------------------------------------
def test_sniff_mime_recognises_common_formats_from_content():
    expectations = {
        png(2, 2): "image/png", jpeg(2, 2): "image/jpeg", gif(2, 2): "image/gif", bmp(2, 2): "image/bmp", webp_x(2, 2): "image/webp",
        b"%PDF-1.7 ...": "application/pdf", b"PK\x03\x04rest": "application/zip", b"\x1f\x8b\x08": "application/gzip",
        b"ID3\x03": "audio/mpeg", b"OggS\0": "audio/ogg", b"fLaC\0": "audio/flac", b"\x00\x00\x01\x00": "image/x-icon",
        b"RIFF\0\0\0\0WAVEfmt ": "audio/wav", b"\0\0\0\x18ftypmp42": "video/mp4",
        b'<svg xmlns="http://www.w3.org/2000/svg"></svg>': "image/svg+xml", b"<?xml version='1.0'?><svg></svg>": "image/svg+xml",
        b"<?xml version='1.0'?><root/>": "text/xml", b'{"a": 1}': "application/json", b"[1, 2]": "application/json",
        b"{not json": "text/plain", b"just text\n": "text/plain", b"\xff\xfe\x00\x80": "application/octet-stream",
    }
    for data, mime in expectations.items():
        assert sniff_mime(data) == mime, (data[:12], mime)


def test_image_size_for_every_supported_format_and_garbage():
    for build in (png, gif, bmp, jpeg, webp_x, webp_l, webp_lossy):
        assert image_size(build(640, 480)) == (640, 480), build.__name__
    assert image_size(b"not an image") is None and image_size(png(1, 1)[:12]) is None and image_size(gif(1, 1)[:6]) is None
    assert image_size(b"BM" + b"\0" * 5) is None and image_size(b"RIFF\0\0\0\0WEBPXXXX" + b"\0" * 20) is None
    assert image_size(b"\xff\xd8\xff\xd9" + b"\0" * 20) is None                            # jpeg without a frame header
    skip = b"\xff\xd8" + b"\xff\x01" + b"\xff\xd0" + b"\x00" + b"\xff\xe1\x00\x06abcd" + b"\xff\xc2\x00\x11\x08" + struct.pack(">HH", 7, 9) + b"\0" * 10
    assert image_size(skip) == (9, 7)                                                    # skips restart/APP markers, reads SOF2


async def test_image_and_mimes_rules_judge_content_not_the_clients_claims():
    assert (await run({"f": _up(png(4, 4), "x.png")}, {"f": "image"}))[0]
    assert not (await run({"f": _up(b"<?php evil ?>", "shell.png")}, {"f": "image"}))[0]       # a .png name proves nothing
    assert not (await run({"f": "text"}, {"f": "image"}))[0] and not (await run({"f": _up(b"", "")}, {"f": "image"}))[0]
    svg = _up(b'<svg xmlns="x"></svg>', "a.svg")
    assert not (await run({"f": svg}, {"f": "image"}))[0] and (await run({"f": svg}, {"f": "image:allow_svg"}))[0]
    assert (await run({"f": _up(jpeg(2, 2), "a.jpg")}, {"f": "mimes:jpg,png"}))[0]
    assert not (await run({"f": _up(jpeg(2, 2), "a.jpg")}, {"f": "mimes:png"}))[0]
    assert (await run({"f": _up(b"hello", "a.dat")}, {"f": "mimes:txt"}))[0]
    assert not (await run({"f": _up(b"<?php ?>", "a.jpg")}, {"f": "mimes:jpg"}))[0] and not (await run({"f": "x"}, {"f": "mimes:jpg"}))[0]
    assert (await run({"f": _up(png(1, 1), "a.png")}, {"f": "mimetypes:image/png"}))[0]
    assert (await run({"f": _up(png(1, 1), "a.png")}, {"f": "mimetypes:video/*,image/*"}))[0]
    assert not (await run({"f": _up(png(1, 1), "a.png")}, {"f": "mimetypes:application/pdf"}))[0] and not (await run({"f": 5}, {"f": "mimetypes:a/b"}))[0]
    assert (await run({"f": _up(b"x", "a.JPG")}, {"f": "extensions:jpg,png"}))[0] and not (await run({"f": _up(b"x", "a.gif")}, {"f": "extensions:jpg"}))[0]
    assert not (await run({"f": "a.jpg"}, {"f": "extensions:jpg"}))[0]


async def test_dimensions_rule_and_fluent_builder():
    img = lambda w, h: _up(png(w, h), "a.png")       # noqa: E731
    assert (await run({"f": img(100, 200)}, {"f": "dimensions:min_width=100,min_height=200"}))[0]
    assert not (await run({"f": img(99, 200)}, {"f": "dimensions:min_width=100"}))[0]
    assert (await run({"f": img(100, 50)}, {"f": "dimensions:max_width=100,max_height=50,width=100,height=50"}))[0]
    assert not (await run({"f": img(101, 50)}, {"f": "dimensions:max_width=100"}))[0] and not (await run({"f": img(10, 51)}, {"f": "dimensions:max_height=50"}))[0]
    assert not (await run({"f": img(10, 10)}, {"f": "dimensions:width=11"}))[0] and not (await run({"f": img(10, 10)}, {"f": "dimensions:height=11"}))[0]
    assert (await run({"f": img(300, 200)}, {"f": "dimensions:ratio=3/2"}))[0] and (await run({"f": img(300, 200)}, {"f": "dimensions:ratio=1.5"}))[0]
    assert not (await run({"f": img(100, 100)}, {"f": "dimensions:ratio=3/2"}))[0] and not (await run({"f": _up(png(5, 0), "a.png")}, {"f": "dimensions:ratio=1"}))[0]
    assert not (await run({"f": _up(b"junk", "a.png")}, {"f": "dimensions:min_width=1"}))[0] and not (await run({"f": "x"}, {"f": "dimensions:min_width=1"}))[0]
    assert (await run({"f": img(10, 10)}, {"f": "dimensions:unknown=1"}))[0]                 # unknown constraints are ignored
    fluent = Rule.dimensions().min_width(10).max_width(20).min_height(1).max_height(20).width(15).height(15).ratio(1)
    assert (await run({"f": img(15, 15)}, {"f": [fluent]}))[0]
    ok, v = await run({"f": img(50, 50)}, {"f": [Rule.dimensions().max_width(20)]})
    assert not ok and "dimensions" in v.errors().first("f")


# ---- network & auth rules ------------------------------------------------------------------------------------------------------
async def test_active_url_resolves_hostnames():
    assert (await run({"u": "http://localhost/x"}, {"u": "active_url"}))[0]
    assert not (await run({"u": "http://definitely-not-real.invalid/"}, {"u": "active_url"}))[0]
    assert not (await run({"u": "not-a-url"}, {"u": "active_url"}))[0] and not (await run({"u": 5}, {"u": "active_url"}))[0]


async def test_email_option_variants():
    ok = lambda value, rule: run({"e": value}, {"e": rule})                                    # noqa: E731
    assert (await ok("a@localhost.localdomain", "email:rfc,strict"))[0] and not (await ok("a@@b.co", "email"))[0]
    assert not (await ok("é@b.co", "email"))[0] and (await ok("é@b.co", "email:filter_unicode"))[0]
    assert (await ok("a@localhost", "email:dns")) is not None and not (await ok("a@nope.invalid", "email:dns"))[0]
    assert not (await ok("a@" + "x" * 300 + ".com", "email"))[0] and not (await ok(5, "email"))[0]
    assert (await ok("a@example.com", "email:spoof"))[0] and not (await ok("a@exаmple.com", "email:spoof"))[0]     # Cyrillic а
    assert (await ok("a@exаmple.com", "email"))[0] is False                                                       # non-ASCII needs filter_unicode


async def test_current_password_checks_the_authenticated_users_password(app, client):
    from app.models.user import User

    user = await User.create({"name": "P", "email": "p@example.com", "password": app.make("hash").make("s3cret!pw", n=16)})
    mk = lambda pw, rule="current_password": Validator({"pw": pw}, {"pw": rule}, app=app)       # noqa: E731
    assert not await mk("s3cret!pw").passes()                                                    # nobody logged in
    client.acting_as(user)
    assert await mk("s3cret!pw").passes() and not await mk("wrong").passes()
    client.acting_as(user, "api")
    assert await mk("s3cret!pw", "current_password:api").passes()


# ---- tz data ----------------------------------------------------------------------------------------------------------------------
def test_country_zone_lookup_falls_back_when_the_system_has_no_zone_tab(monkeypatch):
    from kitsune.validation import rules_extra

    assert "Asia/Tokyo" in rules_extra._country_zones("JP")
    monkeypatch.setattr(zoneinfo, "TZPATH", ())
    assert "Asia/Tokyo" in rules_extra._country_zones("JP")                                      # tzdata package fallback
    import importlib.resources

    monkeypatch.setattr(importlib.resources, "files", lambda *_: (_ for _ in ()).throw(ModuleNotFoundError()))
    with pytest.raises(RuntimeError, match="tzdata"):
        rules_extra._country_zones("JP")


async def test_messages_are_substituted_for_the_new_rules():
    msgs = lambda data, rule: run(data, {"f": rule})                                             # noqa: E731
    cases = [
        ({"t": "x", "f": "no"}, "accepted_if:t,x", "must be accepted when t is x"),
        ({"f": "1.234"}, "decimal:2", "must have 2 decimal places"), ({"f": "1.2"}, "decimal:2,3", "2-3 decimal places"),
        ({"f": 7}, "multiple_of:5", "multiple of 5"), ({"f": "123"}, "max_digits:2", "not have more than 2 digits"),
        ({"f": "12"}, "min_digits:5", "at least 5 digits"), ({"f": "x"}, "date_equals:2020-01-01", "equal to 2020-01-01"),
        ({"a": 1, "f": 1}, "missing_with:a", "missing when a is present"), ({"a": 1, "b": 1}, "present_with_all:a,b", "a / b are present"),
        ({"f": "v", "o": "w"}, "prohibits:o", "prohibits o"), ({"f": "foobar"}, "doesnt_start_with:foo", "must not start with one of the following: foo"),
        ({"f": {"a": 1}}, "required_array_keys:a,b", "entries for: a, b"), ({"t": "y"}, "present_unless:t,x", "unless t is x"),
        ({"f": "é"}, "encoding:ascii", "encoded in ascii"),
    ]
    for data, rule, expected in cases:
        ok, v = await msgs(data, rule)
        assert not ok and expected in v.errors().first("f"), (rule, v.errors().to_dict())


async def test_unknown_encoding_and_non_numeric_decimal_are_rejected_not_crashes():
    assert not (await run({"f": "z"}, {"f": "encoding:not-a-codec"}))[0]
    assert not (await run({"f": "abc"}, {"f": "decimal:2"}))[0]
