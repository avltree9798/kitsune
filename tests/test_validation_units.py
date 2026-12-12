"""Validator internals, rule edge cases, rule objects, form requests and message bags."""
import datetime as dt
import enum

import pytest
from starlette.datastructures import UploadFile

from kitsune.http.request import Request
from kitsune.validation import FormRequest, MessageBag, Rule, ValidationException, Validator
from kitsune.validation import rules as R
from kitsune.validation.rule_objects import Password
from kitsune.validation.validator import MISSING, _balanced_regex, _set_path
from app.models.user import User


async def fails(data, rules, app=None, **kw):
    v = Validator.make(data, rules, app=app, **kw)
    await v.fails()
    return v.errors().to_dict()


async def passes(data, rules, app=None):
    return await Validator.make(data, rules, app=app).passes()


def upload(name="a.txt", content=b"x"):
    import io

    return UploadFile(io.BytesIO(content), size=len(content), filename=name)


def test_number_and_date_helpers():
    assert R.is_numeric(1) and R.is_numeric(" 1.5 ") and not R.is_numeric(True) and not R.is_numeric("nan") and not R.is_numeric(float("inf")) and not R.is_numeric(None)
    assert not R.is_numeric("abc") and not R.is_numeric("inf") and not R.is_numeric(float("nan")) and not R.is_numeric([1])
    assert R.to_number(5) == 5 and R.to_number("7") == 7 and R.to_number(" 7 ") == 7 and R.to_number("7.5") == 7.5 and R.to_number("7.0") == 7.0 and isinstance(R.to_number("7.0"), float)
    assert R.to_datetime(dt.datetime(2024, 1, 1)) == dt.datetime(2024, 1, 1) and R.to_datetime(dt.date(2024, 1, 2)) == dt.datetime(2024, 1, 2) and R.to_datetime(5) is None
    now = dt.datetime.now()
    assert abs((R.to_datetime("now") - now).total_seconds()) < 5
    today = R.to_datetime("today")
    assert today.hour == 0 and R.to_datetime("tomorrow") - today == dt.timedelta(days=1) and today - R.to_datetime("yesterday") == dt.timedelta(days=1)
    assert R.to_datetime("2024-05-06T07:08:09Z") == dt.datetime(2024, 5, 6, 7, 8, 9) and R.to_datetime("garbage") is None


async def test_presence_rules():
    assert await fails({}, {"a": "required"}) == {"a": ["The a field is required."]}
    assert await passes({"a": 0}, {"a": "required"}) and not await passes({"a": ""}, {"a": "required"}) and not await passes({"a": []}, {"a": "required"})
    assert await passes({"a": upload()}, {"a": "required"}) and not await passes({"a": upload("")}, {"a": "required"})
    assert await passes({"a": None}, {"a": "present"}) and not await passes({}, {"a": "present"})
    assert await passes({}, {"a": "filled"}) and await passes({"a": "x"}, {"a": "filled"}) and not await passes({"a": ""}, {"a": "filled"})
    assert not await passes({"b": "1"}, {"a": "required_with:b"}) and await passes({}, {"a": "required_with:b"}) and await passes({"b": "1", "a": "x"}, {"a": "required_with:b"})
    assert not await passes({"b": "1", "c": "2"}, {"a": "required_with_all:b,c"}) and await passes({"b": "1"}, {"a": "required_with_all:b,c"})
    assert not await passes({}, {"a": "required_without:b"}) and await passes({"b": "1"}, {"a": "required_without:b"})
    assert not await passes({}, {"a": "required_without_all:b,c"}) and await passes({"b": "1"}, {"a": "required_without_all:b,c"})
    assert not await passes({"a": "x"}, {"a": "prohibited"}) and await passes({}, {"a": "prohibited"}) and await passes({"a": ""}, {"a": "prohibited"})
    assert await passes({"a": upload()}, {"a": "file"}) and not await passes({"a": "text"}, {"a": "file"})
    assert await passes({"a": '{"k": 1}'}, {"a": "json"}) and not await passes({"a": "{bad"}, {"a": "json"}) and not await passes({"a": 5}, {"a": "json"})


async def test_string_and_membership_rules():
    assert await passes({"a": "abc123"}, {"a": r"regex:/^[a-z]+\d+$/"}) and not await passes({"a": "123"}, {"a": r"regex:/^[a-z]+$/"})
    assert await passes({"a": "ABC"}, {"a": "regex:/abc/i"}) and await passes({"a": "x\nabc"}, {"a": "regex:/^abc$/m"}) and await passes({"a": "x\nabc"}, {"a": "regex:/x.abc/s"})
    assert await passes({"a": "abc"}, {"a": "regex:#^a#"}) and await passes({"a": "abc"}, {"a": "regex:~^a~"}) and await passes({"a": "abc"}, {"a": "regex:^a"}) and await passes({"a": 5}, {"a": "regex:5"})
    assert not await passes({"a": ["x"]}, {"a": "regex:x"}) and await passes({"a": "abc"}, {"a": "not_regex:/^z/"}) and not await passes({"a": "abc"}, {"a": "not_regex:/^a/"})
    assert await passes({"a": "abc"}, {"a": "regex:/a|b/"})                                    # a pipe inside a regex is not a rule separator
    assert await passes({"a": ["a", "b"]}, {"a": "in:a,b,c"}) and not await passes({"a": ["a", "z"]}, {"a": "in:a,b,c"}) and await passes({"a": True}, {"a": "in:1,0"})
    assert await passes({"a": "z"}, {"a": "not_in:a,b"}) and not await passes({"a": "a"}, {"a": "not_in:a,b"})
    assert await passes({"a": "ABC"}, {"a": "uppercase"}) and not await passes({"a": "Abc"}, {"a": "uppercase"}) and not await passes({"a": 5}, {"a": "uppercase"})
    assert await passes({"a": "abc"}, {"a": "starts_with:x,a"}) and not await passes({"a": "abc"}, {"a": "ends_with:x"}) and not await passes({"a": 1}, {"a": "starts_with:1"})
    assert await passes({"a": "12345"}, {"a": "digits_between:3,6"}) and not await passes({"a": "12"}, {"a": "digits_between:3,6"}) and not await passes({"a": "ab"}, {"a": "digits_between:1,6"})
    assert _balanced_regex("regex:abc") and _balanced_regex("regex:") and _balanced_regex("regex:/a/") and not _balanced_regex("regex:/a")


async def test_distinct_and_sizes_and_dates():
    items = {"items": [{"n": "a"}, {"n": "b"}, {"n": "a"}], "plain": ["x", "x"]}
    errors = await fails(items, {"items.*.n": "distinct", "plain.*": "distinct"})
    assert "items.0.n" in errors and "items.2.n" in errors and "items.1.n" not in errors and "plain.0" in errors
    assert await passes({"a": "x"}, {"a": "distinct"})                                          # no index in the path: nothing to compare
    assert await passes({"a": upload("f.txt", b"x" * 2048)}, {"a": "file|max:3"}) and not await passes({"a": upload("f.txt", b"x" * 2048)}, {"a": "file|max:1"})
    assert await passes({"a": [1, 2]}, {"a": "array|size:2"}) and await passes({"a": "abc"}, {"a": "between:2,4"}) and await passes({"a": "10"}, {"a": "numeric|min:5"})
    assert await passes({"a": "2024-05-06"}, {"a": "date|after:2024-01-01|before:2025-01-01|after_or_equal:2024-05-06|before_or_equal:2024-05-06"})
    assert not await passes({"a": "2024-05-06"}, {"a": "after:tomorrow"}) and await passes({"a": "2999-01-01"}, {"a": "after:now"}) and not await passes({"a": "garbage"}, {"a": "after:2020-01-01"})
    assert await passes({"a": "2024-05-06", "b": "2024-01-01"}, {"a": "after:b"}) and not await passes({"a": "2024-05-06"}, {"a": "after:nonexistent_field_or_garbage"})


async def test_database_rules_with_connection_prefixes_and_conditions(app, client):
    user = await User.create({"name": "A", "email": "a@example.com", "password": "x"})
    await User.create({"name": "B", "email": "b@example.com", "password": "x"})
    sqlite_connection = app.make("config").get("database.default")
    assert not await passes({"email": "a@example.com"}, {"email": "unique:users"}, app)
    assert await passes({"email": "new@example.com"}, {"email": "unique:users"}, app)
    assert not await passes({"email": "a@example.com"}, {"email": f"unique:{sqlite_connection}.users,email,NULL"}, app)
    assert await passes({"email": "a@example.com"}, {"email": f"unique:users,email,{user.id}"}, app)
    assert not await passes({"email": "a@example.com"}, {"email": "unique:users,email,999"}, app)
    assert not await passes({"email": "a@example.com"}, {"email": "unique:users,email,not-a-number"}, app)         # an unusable ignore id excludes nothing
    assert await passes({"email": "a@example.com"}, {"email": "unique:users,email,,id,name,Z"}, app)               # extra where pairs narrow the uniqueness check
    assert not await passes({"email": "a@example.com"}, {"email": "unique:users,email,,id,name,A"}, app)
    assert await passes({"email": "a@example.com"}, {"email": "unique:users,email,,id,name,B"}, app)
    assert await passes({"id": "abc"}, {"id": "unique:users,id"}, app)
    assert await passes({"email": "a@example.com"}, {"email": "exists:users,email"}, app) and not await passes({"email": "zzz"}, {"email": "exists:users,email"}, app)


async def test_rule_objects_and_database_rule_builders(app, client):
    user = await User.create({"name": "A", "email": "a@example.com", "password": "x"})
    await User.create({"name": "B", "email": "b@example.com", "password": "x"})
    assert not await passes({"email": "a@example.com"}, {"email": [Rule.unique("users")]}, app)
    assert await passes({"email": "a@example.com"}, {"email": [Rule.unique("users").ignore(user)]}, app)
    assert await passes({"email": "a@example.com"}, {"email": [Rule.unique("users").ignore(user.id, "id")]}, app)
    assert await passes({"email": "a@example.com"}, {"email": [Rule.unique("users", "email").where("name", "B")]}, app)
    assert not await passes({"email": "a@example.com"}, {"email": [Rule.unique("users", "email").where_not("name", "B")]}, app)
    assert not await passes({"email": "a@example.com"}, {"email": [Rule.unique("users", "email").where_null("remember_token")]}, app)
    assert await passes({"email": "a@example.com"}, {"email": [Rule.exists("users", "email")]}, app) and not await passes({"email": "q"}, {"email": [Rule.exists("users")]}, app)
    assert await passes({"ids": [user.id]}, {"ids": [Rule.exists("users", "id")]}, app) and not await passes({"ids": [user.id, 9999]}, {"ids": [Rule.exists("users", "id")]}, app)
    assert not await passes({"ids": ["nope"]}, {"ids": [Rule.exists("users", "id")]}, app) and await passes({"email": "a@example.com"}, {"email": [Rule.exists("users", "email").where("name", "A")]}, app)
    assert await passes({"a": "x"}, {"a": [Rule.in_(["x", "y"])]}) and not await passes({"a": "z"}, {"a": [Rule.in_(["x"])]}) and await passes({"a": "z"}, {"a": [Rule.not_in(["x"])]}) and not await passes({"a": "x"}, {"a": [Rule.not_in(["x"])]})

    class Colour(enum.Enum):
        RED = "red"

    assert await passes({"a": "red"}, {"a": [Rule.enum(Colour)]}) and not await passes({"a": "blue"}, {"a": [Rule.enum(Colour)]})


async def test_password_rule_flags():
    assert await passes({"p": "Abcdef1!"}, {"p": [Password.default()]}) and not await passes({"p": "short"}, {"p": [Password.min(8)]})
    assert not await passes({"p": 123456789}, {"p": [Password.min(3)]})
    weak = {"p": "12345678"}
    for rule, bad, good in ((Password.min(8).letters(), weak, "abcdefgh"), (Password.min(8).mixed_case(), {"p": "abcdefgh"}, "Abcdefgh"), (Password.min(8).numbers(), {"p": "abcdefgh"}, "abcdefg1"),
                            (Password.min(8).symbols(), {"p": "abcdefgh"}, "abcdefg!")):
        assert not await passes(bad, {"p": [rule]}) and await passes({"p": good}, {"p": [rule]})


async def test_validator_structure_wildcards_nested_paths_and_after_hooks():
    seen = []
    v = Validator.make({"users": [{"name": "A"}, {"name": ""}], "meta": {"k": "v"}}, {"users.*.name": "required", "meta.k": "required", "users.9.name": "sometimes|required", "ghost.*.x": "required"})
    v.after(lambda validator: seen.append("sync"))

    async def later(validator):
        seen.append("async")

    v.after(later)
    assert await v.fails() and seen == ["sync", "async"] and "users.1.name" in v.errors().to_dict()
    assert await v.fails() and seen == ["sync", "async"]                                         # a second look doesn't re-run anything
    assert Validator.make({"a": {"b": 1}}, {"a.*.c": "required"}).get_value("a.b") == 1
    assert (await Validator.make({"a": {"x": 1, "y": 2}}, {"a.*": "integer"}).validate()) == {"a": {"x": 1, "y": 2}}
    validated = await Validator.make({"rows": [{"a": 1}, {"a": 2}], "n": {"m": {"deep": 3}}, "extra": "dropped"}, {"rows.*.a": "integer", "n.m.deep": "integer"}).validate()
    assert validated == {"rows": [{"a": 1}, {"a": 2}], "n": {"m": {"deep": 3}}}
    out = {}
    _set_path(out, ["a", "0", "b"], 1)
    _set_path(out, ["a", "2", "b"], 3)
    _set_path(out, ["a", "0", "c"], 2)
    _set_path(out, ["a", "1"], "direct")
    assert out == {"a": [{"b": 1, "c": 2}, "direct", {"b": 3}]}
    _set_path(out, ["z", "y", "x"], 1)
    _set_path(out, ["z", "y", "w"], 2)
    assert out["z"] == {"y": {"x": 1, "w": 2}}
    sparse = {}
    _set_path(sparse, ["l", "1", "k"], 1)
    assert sparse == {"l": [None, {"k": 1}]}
    with pytest.raises(ValidationException):
        await Validator.make({}, {"a": "required"}).validate()
    assert Validator.make({}, {}).plain_attribute("a.b.c") == "c" and MISSING is not None


async def test_value_kinds_and_database_access_without_an_application(app, client):
    v = Validator.make({}, {"n": "numeric", "s": "string"})
    await v.passes()
    assert v.value_kind("n", "5") == "numeric" and v.value_kind("s", "5") == "string" and v.value_kind("x", True) == "string" and v.value_kind("x", 5) == "numeric"
    assert v.value_kind("x", upload()) == "file" and v.value_kind("x", [1]) == "array" and v.value_kind("x", {"a": 1}) == "array"
    assert Validator.make({}, {}).value_kind("x", "5") == "string"
    with pytest.raises(RuntimeError, match="need the application"):
        Validator.make({}, {}).database()
    assert Validator.make({}, {}, app=app).database() is app.make("db")
    assert Validator.make({}, {}, app=app).db() is app.make("db") and Validator.make({}, {}, app=app).db(app.make("config").get("database.default")) is not None
    assert Validator.make({}, {}).db() is not None


async def test_rule_object_forms_and_unknown_rule_types():
    class Legacy:
        def passes(self, attribute, value):
            return value == "ok"

        def message(self):
            return "The :attribute must be ok."

    class LegacyNoMessage:
        def passes(self, attribute, value):
            return False

    async def closure(attribute, value, fail):
        if value != "fine":
            fail("Closure says no.")

    assert await passes({"a": "ok"}, {"a": [Legacy()]}) and (await fails({"a": "no"}, {"a": [Legacy()]}))["a"] == ["The a must be ok."]
    assert (await fails({"a": "no"}, {"a": [LegacyNoMessage()]}))["a"] == ["The a field is invalid."]
    assert await passes({"a": "fine"}, {"a": [closure]}) and (await fails({"a": "x"}, {"a": [closure]}))["a"] == ["Closure says no."]
    with pytest.raises(TypeError, match="Invalid validation rule"):
        await passes({"a": "x"}, {"a": [object()]})


# ---- exceptions, bags, form requests -------------------------------------------------------------------------------------------------------
def test_validation_exception_summaries_and_factories():
    assert ValidationException(MessageBag()).args[0] == "The given data was invalid."
    assert ValidationException(MessageBag({"a": ["One."]})).args[0] == "One."
    assert ValidationException(MessageBag({"a": ["One."], "b": ["Two."]})).args[0] == "One. (and 1 more error)"
    assert ValidationException(MessageBag({"a": ["One."], "b": ["Two."], "c": ["Three."]})).args[0] == "One. (and 2 more errors)"
    built = ValidationException.with_messages({"email": "Taken.", "name": ["A", "B"]})
    assert built.errors.get("email") == ["Taken."] and built.errors.get("name") == ["A", "B"] and built.status == 422
    plain = ValidationException({"a": ["x"]}, status=400, redirect_to="/back", error_bag="login")
    assert plain.errors.first("a") == "x" and plain.status == 400 and plain.redirect_to == "/back" and plain.error_bag == "login"


def test_message_bag_wildcards_and_helpers():
    bag = MessageBag({"items.0.name": ["a"], "items.1.name": ["b"], "other": ["c"]})
    assert bag.get("items.*.name") == ["a", "b"] and bag.first("items.*.name") == "a" and bag.first("zzz") == "" and bag.first("zzz", "dflt") == "dflt"
    assert bag.first() == "a" and MessageBag().first() == "" and MessageBag().first(default="none") == "none"
    assert bool(MessageBag()) is True and sorted(bag) == ["a", "b", "c"] and "other" in bag and "zzz" not in bag and 5 not in bag
    assert bag["other"] == ["c"] and bag.get("zzz", ["d"]) == ["d"] and bag.__json__() == bag.to_dict()


async def test_form_requests_authorise_prepare_and_expose_validated_data(app, client):
    class Form(FormRequest):
        def rules(self):
            return {"name": "required|string", "age": "integer"}

        def messages(self):
            return {"name.required": "Name please."}

        def attributes(self):
            return {"age": "years"}

        async def prepare_for_validation(self):
            self.merge({"name": (self.input("name") or "").strip()})

        def with_validator(self, validator):
            validator.after(lambda v: self.after_called.append(1))

    Form.after_called = []

    def request(body):
        r = Request(Request.create("/x", "POST").scope | {"app": app})
        r._input = body
        return r

    form = await Form(request({"name": "  Ann ", "age": "3", "stray": 1})).resolve()
    assert form.validated() == {"name": "Ann", "age": "3"} and form.validated("name") == "Ann" and form.validated("zzz", "d") == "d" and form.safe() == form.validated()
    assert form.input("stray") == 1 and Form.after_called == [1]                              # unknown attributes fall through to the wrapped request
    with pytest.raises(ValidationException) as e:
        await Form(request({"name": "   "})).resolve()
    assert e.value.errors.first("name") == "Name please."
    with pytest.raises(RuntimeError, match="not been validated"):
        Form(request({})).validated()

    class Forbidden(FormRequest):
        def authorise(self):
            return False

    from kitsune.http.exceptions import AuthorisationException

    with pytest.raises(AuthorisationException):
        await Forbidden(request({})).resolve()
    assert FormRequest(request({})).rules() == {} and FormRequest(request({})).messages() == {} and FormRequest(request({})).attributes() == {}
    assert (await FormRequest(request({})).resolve()).validated() == {}
