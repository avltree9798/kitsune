"""Every validation rule, positive and negative, plus the machinery around them."""
import pytest

from kitsune.validation import Password, Rule, ValidationException, Validator


async def check(data, rules, **kw):
    v = Validator(data, rules, **kw)
    return await v.passes(), v


CASES = [
    # (rule, passing value, failing value)
    ("required", "x", ""), ("required", 0, None), ("required", [1], []),
    ("string", "a", 5), ("integer", "12", "1.5"), ("integer", 7, True), ("numeric", "1.5", "abc"), ("numeric", 3, "nan"),
    ("boolean", "true", "maybe"), ("boolean", 0, "2"), ("array", [1], "x"), ("email", "a@b.co", "a@@b"), ("email", "a.b+c@sub.example.org", "a..b@x.co"),
    ("url", "https://x.io/p?q=1", "not a url"), ("uuid", "123e4567-e89b-12d3-a456-426614174000", "123"),
    ("ip", "10.0.0.1", "999.1.1.1"), ("ip", "::1", "x"), ("json", '{"a":1}', "{a:1}"),
    ("alpha", "abc", "ab1"), ("alpha_num", "ab1", "a b"), ("alpha_dash", "a-b_1", "a b"),
    ("lowercase", "abc", "Abc"), ("uppercase", "ABC", "AbC"),
    ("min:3", "abc", "ab"), ("max:3", "abc", "abcd"), ("size:3", "abc", "ab"), ("between:2,4", "abc", "a"),
    ("min:3|numeric", 5, 2), ("max:10|integer", 10, 11), ("min:2", [1, 2], [1]), ("between:1,3", [1, 2], []),
    ("digits:4", "1234", "123"), ("digits_between:2,4", "123", "1"),
    ("in:a,b", "a", "c"), ("not_in:a,b", "c", "a"), ("starts_with:foo,bar", "foobar", "baz"), ("ends_with:z", "az", "ab"),
    ("regex:/^[a-z]+$/", "abc", "ABC"), ("not_regex:/\\d/", "abc", "a1"),
    ("date", "2024-02-29", "2024-13-45"), ("date_format:%d/%m/%Y", "01/02/2024", "2024-02-01"),
    ("after:2020-01-01", "2021-01-01", "2019-01-01"), ("before:2020-01-01", "2019-01-01", "2021-01-01"),
    ("after_or_equal:2020-01-01", "2020-01-01", "2019-12-31"), ("before_or_equal:2020-01-01", "2020-01-01", "2020-01-02"),
    ("gt:5", 6, 5), ("gte:5", 5, 4), ("lt:5", 4, 5), ("lte:5", 5, 6),
    ("accepted", "yes", "no"), ("declined", "no", "yes"),
]


@pytest.mark.parametrize("rule,good,bad", CASES, ids=[f"{r}:{g!r}" for r, g, _ in CASES])
async def test_rule_passes_and_fails(rule, good, bad):
    ok, _ = await check({"f": good}, {"f": rule})
    assert ok, f"{rule} should accept {good!r}"
    ok, v = await check({"f": bad}, {"f": rule})
    assert not ok, f"{rule} should reject {bad!r}"
    assert v.errors().first("f")


async def test_missing_and_blank_values_skip_non_implicit_rules_but_not_required():
    assert (await check({}, {"f": "email|min:3"}))[0]
    assert (await check({"f": ""}, {"f": "email"}))[0]
    assert not (await check({}, {"f": "required"}))[0]
    assert not (await check({"f": None}, {"f": "string"}))[0]            # null is present: `string` fails
    assert (await check({"f": None}, {"f": "nullable|string"}))[0]
    assert (await check({}, {"f": "sometimes|required"}))[0]
    assert not (await check({"f": ""}, {"f": "sometimes|required"}))[0]


async def test_cross_field_rules():
    assert (await check({"p": "a", "p_confirmation": "a"}, {"p": "confirmed"}))[0]
    assert not (await check({"p": "a", "p_confirmation": "b"}, {"p": "confirmed"}))[0]
    assert (await check({"a": 1, "b": 1}, {"b": "same:a"}))[0] and not (await check({"a": 1, "b": 2}, {"b": "same:a"}))[0]
    assert (await check({"a": 1, "b": 2}, {"b": "different:a"}))[0]
    assert not (await check({"t": "x"}, {"c": "required_if:t,x"}))[0] and (await check({"t": "y"}, {"c": "required_if:t,x"}))[0]
    assert (await check({"t": "x"}, {"c": "required_unless:t,x"}))[0] and not (await check({"t": "y"}, {"c": "required_unless:t,x"}))[0]
    assert not (await check({"a": "1"}, {"c": "required_with:a"}))[0] and (await check({}, {"c": "required_with:a"}))[0]
    assert not (await check({}, {"c": "required_without:a"}))[0] and (await check({"a": 1}, {"c": "required_without:a"}))[0]
    assert (await check({"max_n": 5, "n": 3}, {"n": "lt:max_n"}))[0]


async def test_wildcards_validate_each_item_and_validated_keeps_list_structure():
    data = {"items": [{"n": "ok"}, {"n": ""}, {"n": "fine"}], "other": "dropped"}
    ok, v = await check(data, {"items.*.n": "required"})
    assert not ok and v.errors().keys() == ["items.1.n"]
    ok, v = await check({"items": [{"n": "a"}, {"n": "b"}]}, {"items.*.n": "required|string"})
    assert ok and v.validated() == {"items": [{"n": "a"}, {"n": "b"}]}
    assert (await check({"tags": ["a", "a"]}, {"tags.*": "distinct"}))[0] is False


async def test_validated_returns_only_fields_that_have_rules():
    v = Validator({"a": 1, "b": 2, "evil": "x"}, {"a": "integer", "b": "integer"})
    assert await v.validate() == {"a": 1, "b": 2}


async def test_custom_messages_attributes_and_message_priority():
    _, v = await check({"name": ""}, {"name": "required"},
                       messages={"name.required": "Specific!", "required": "Generic!"}, attributes={"name": "full name"})
    assert v.errors().first("name") == "Specific!"
    _, v = await check({"name": ""}, {"name": "required"}, messages={"required": "Generic :attribute"}, attributes={"name": "full name"})
    assert v.errors().first("name") == "Generic full name"


async def test_bail_stops_after_first_failure_and_messages_accumulate_otherwise():
    _, v = await check({"f": "x"}, {"f": "bail|integer|min:5"})
    assert len(v.errors().get("f")) == 1
    _, v = await check({"f": "x"}, {"f": "integer|min:5"})
    assert len(v.errors().get("f")) == 2


async def test_size_messages_depend_on_the_value_type():
    assert "characters" in (await check({"f": "ab"}, {"f": "min:5"}))[1].errors().first("f")
    assert "at least 5." in (await check({"f": 2}, {"f": "numeric|min:5"}))[1].errors().first("f")
    assert "items" in (await check({"f": [1]}, {"f": "array|min:5"}))[1].errors().first("f")


async def test_unknown_rule_is_a_programming_error():
    with pytest.raises(ValueError, match="does not exist"):
        await check({"f": "x"}, {"f": "nonsense"})


async def test_validate_raises_validation_exception_with_laravel_summary():
    with pytest.raises(ValidationException) as exc:
        await Validator({}, {"a": "required", "b": "required"}).validate()
    assert exc.value.summary() == "The a field is required. (and 1 more error)" and exc.value.status == 422


async def test_password_rule_object_and_callable_rules():
    rule = Password.min(8).letters().mixed_case().numbers().symbols()
    assert not (await check({"p": "abc"}, {"p": [rule]}))[0]
    assert (await check({"p": "Abcdef1!x"}, {"p": [rule]}))[0]

    def no_spaces(attribute, value, fail):
        if " " in value:
            fail("The :attribute must not contain spaces.")

    ok, v = await check({"u": "a b"}, {"u": [no_spaces]})
    assert not ok and v.errors().first("u") == "The u must not contain spaces."


async def test_in_rule_object_and_required_if_callable():
    assert (await check({"c": "a"}, {"c": [Rule.in_(["a", "b"])]}))[0] and not (await check({"c": "z"}, {"c": [Rule.in_(["a"])]}))[0]
    assert not (await check({"c": "a"}, {"c": [Rule.not_in(["a"])]}))[0]
    assert not (await check({}, {"c": [Rule.required_if(lambda: True)]}))[0] and (await check({}, {"c": [Rule.required_if(lambda: False)]}))[0]


async def test_unique_and_exists_against_the_database(app, client):
    from app.models.user import User

    await User.create({"name": "A", "email": "taken@example.com", "password": "x"})
    mk = lambda data, rules: Validator(data, rules, app=app)           # noqa: E731
    assert not await mk({"email": "taken@example.com"}, {"email": "unique:users,email"}).passes()
    assert await mk({"email": "free@example.com"}, {"email": "unique:users,email"}).passes()
    existing = (await User.first()).id
    assert await mk({"email": "taken@example.com"}, {"email": [Rule.unique("users").ignore(existing)]}).passes()
    assert await mk({"id": existing}, {"id": "exists:users,id"}).passes()
    assert not await mk({"id": 9999}, {"id": "exists:users,id"}).passes()
    assert await mk({"email": "taken@example.com"}, {"email": [Rule.exists("users", "email")]}).passes()


async def test_database_rules_accept_string_ids_from_forms_and_reject_impossible_values(app, client):
    """Form fields arrive as strings; PostgreSQL will not compare '5' with an integer column, so values are coerced first."""
    from app.models.user import User

    user = await User.create({"name": "S", "email": "s@example.com", "password": "x"})
    mk = lambda data, rules: Validator(data, rules, app=app)           # noqa: E731
    assert await mk({"id": str(user.id)}, {"id": "exists:users,id"}).passes()
    assert not await mk({"id": "abc"}, {"id": "exists:users,id"}).passes()                 # cannot exist, and must not be a 500
    assert not await mk({"id": [str(user.id), "9999"]}, {"id": "exists:users,id"}).passes()
    assert await mk({"id": [str(user.id), str(user.id)]}, {"id": "exists:users,id"}).passes()
    assert await mk({"id": "abc"}, {"id": "unique:users,id"}).passes()                     # cannot collide
    assert not await mk({"id": str(user.id)}, {"id": "unique:users,id"}).passes()
    assert await mk({"email": "s@example.com"}, {"email": "unique:users,email,%d,id" % user.id}).passes()
    assert await mk({"email": "s@example.com"}, {"email": "unique:users,email,notanumber"}).passes() is False
    assert await mk({"id": str(user.id)}, {"id": [Rule.exists("users")]}).passes()
    assert not await mk({"id": "abc"}, {"id": [Rule.exists("users")]}).passes()
    assert await mk({"id": "abc"}, {"id": [Rule.unique("users")]}).passes()
    assert await mk({"email": "s@example.com"}, {"email": [Rule.unique("users").ignore(str(user.id))]}).passes()
