"""Container, type coercion, configuration repository and database manager."""
import abc
import typing
import uuid

import pytest

from kitsune.config.repository import Repository
from kitsune.container import BindingResolutionError, Container, type_hints, unwrap_optional
from kitsune.database.coerce import NotCoercible, coerce, coerce_for_column, kind_of_annotation, kind_of_type


class Dep:
    pass


class Needs:
    def __init__(self, dep: Dep, name: str = "n", opt: typing.Optional[Dep] = None):
        self.dep, self.name, self.opt = dep, name, opt


class Untyped:
    def __init__(self, thing):
        self.thing = thing


class Abstract(abc.ABC):
    @abc.abstractmethod
    def go(self): ...


class NeedsAbstract:
    def __init__(self, a: Abstract):
        self.a = a


def test_type_hint_helpers():
    def fn(a: "Dep", b: "Missing"):
        pass

    assert type_hints(fn)["a"] == "Dep"                                                             # unresolvable forward reference: raw annotations
    assert type_hints(lambda x: x) == {}
    assert type_hints(Container.make)["abstract"] is typing.Any
    assert unwrap_optional(typing.Optional[int]) is int and unwrap_optional(int | None) is int and unwrap_optional(typing.Union[int, str]) == typing.Union[int, str] and unwrap_optional(int) is int


def test_bindings_aliases_extenders_and_events():
    c = Container()
    c.bind("plain", lambda c: object())
    assert c.make("plain") is not c.make("plain")
    c.singleton("shared", lambda c: object())
    assert c.make("shared") is c.make("shared") and c.bound("shared") and "shared" in c and c["shared"] is c.make("shared") and c.has("shared")
    c.bind_if("shared", lambda c: "replaced")
    c.bind_if("fresh", lambda c: "fresh")
    assert c.make("shared") != "replaced" and c.make("fresh") == "fresh"
    c.alias("shared", "alias1")
    c.alias("alias1", "alias2")
    assert c.make("alias2") is c.make("shared")
    c.instance("inst", [1])
    c.extend("inst", lambda obj, cont: obj + [2])
    assert c.make("inst") == [1, 2]
    c.bind("ext", lambda c: [0])
    c.extend("ext", lambda obj, cont: obj + [1])
    c.extend("ext", lambda obj, cont: obj + [2])
    seen = []
    c.resolving("ext", lambda obj, cont: seen.append(obj))
    assert c.make("ext") == [0, 1, 2] and seen == [[0, 1, 2]]
    c.singleton("parametrised", lambda c, value=0: {"v": value})
    assert c.make("parametrised", value=5) == {"v": 5} and c.make("parametrised") == {"v": 0} and c.make("parametrised") is c.make("parametrised")
    c.forget_instance("parametrised")
    assert c.make("parametrised") is not None
    c._aliases.update({f"loop{i}": f"loop{i + 1}" for i in range(30)})
    assert c._resolve_alias("loop0") == "loop20"                                                   # alias chains are bounded
    with pytest.raises(BindingResolutionError, match="not bound"):
        c.make("nothing")


def test_auto_wiring():
    c = Container()
    built = c.make(Needs)
    assert isinstance(built.dep, Dep) and built.name == "n" and isinstance(built.opt, Dep)
    assert c.make(Needs, name="given").name == "given" and c.make(Dep) is not c.make(Dep)
    with pytest.raises(BindingResolutionError, match="Unresolvable dependency \\[thing\\]"):
        c.make(Untyped)
    c.bind("thing", lambda c: 42)
    assert c.make(Untyped).thing == 42                                                              # an untyped parameter can be satisfied by name
    with pytest.raises(BindingResolutionError, match="abstract"):
        c.make(Abstract)
    with pytest.raises(BindingResolutionError, match="Unresolvable"):
        c.make(NeedsAbstract)
    c.bind(Abstract, lambda c: type("Impl", (Abstract,), {"go": lambda self: 1})())
    assert c.make(NeedsAbstract).a.go() == 1
    with pytest.raises(BindingResolutionError, match="non-class"):
        c.build(lambda: 1)
    assert c.call(lambda dep: dep, {"dep": 5}) == 5 and c.call(lambda d: d, {"d": 1}) == 1
    assert isinstance(c.call(lambda d=None, x=3: x), int)
    c.bind("bound_arg", lambda c: "from-container")
    assert c.call(lambda bound_arg: bound_arg) == "from-container"
    c.bind("typed_name", lambda c: "T")
    assert c.call(lambda x: x, {"x": 1}) == 1


def test_untyped_parameters_without_a_binding_are_errors_not_junk_objects():
    c = Container()
    with pytest.raises(BindingResolutionError):
        c.call(lambda mystery: mystery)


def test_coercion_kinds_and_values():
    assert [kind_of_type(t) for t in ("INTEGER", "bigint", "int4", "point", "interval", "decimal(8,2)", "DOUBLE PRECISION", "real", "uuid", "varchar(10)", "text")] == \
        ["int", "int", "int", "str", "str", "float", "float", "float", "uuid", "str", "str"]
    assert kind_of_annotation(int) == "int" and kind_of_annotation(typing.Optional[float]) == "float" and kind_of_annotation(uuid.UUID) == "uuid" and kind_of_annotation(bool) == "str" and kind_of_annotation(str) == "str"
    assert coerce(" 12 ", "int") == 12 and coerce(5, "int") == 5 and coerce(True, "int") == 1 and coerce("-3", "int") == -3
    for bad in ("abc", "1.5", None, 1.5):
        with pytest.raises(NotCoercible):
            coerce(bad, "int")
    assert coerce("1.5", "float") == 1.5 and coerce(2, "float") == 2 and coerce(2.5, "float") == 2.5
    with pytest.raises(NotCoercible):
        coerce("x", "float")
    u = uuid.uuid4()
    assert coerce(str(u), "uuid") == u and coerce(u, "uuid") is u and coerce("anything", "str") == "anything"
    with pytest.raises(NotCoercible):
        coerce("nope", "uuid")


async def test_column_kinds_are_reflected_once_and_cached(app, client):
    db = app.make("db")
    assert await coerce_for_column(db, "users", "id", "7") == 7 and await coerce_for_column(db, "users", "email", "7") == "7"
    assert db._column_kinds[("users", "id")] == "int"
    assert await coerce_for_column(db, "users", "no_such_column", "x") == "x"


def test_config_repository(tmp_path):
    repo = Repository({"a": {"b": 1}})
    assert repo.has("a.b") and not repo.has("a.c") and repo.get("a.b") == 1 and repo.get("zzz", "d") == "d" and repo["a.b"] == 1 and repo.all() == {"a": {"b": 1}}
    repo.set("a.c", 2)
    repo.set({"x.y": 1, "z": 2})
    repo.push("list", 1)
    repo.push("list", 2)
    repo.forget("a.b")
    assert repo.get("a") == {"c": 2} and repo.get("x.y") == 1 and repo.get("list") == [1, 2] and repo.get() == repo.items
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "one.py").write_text("config = {'k': 'v'}\n")
    (directory / "_skipped.py").write_text("config = {'k': 'no'}\n")
    (directory / "notdict.py").write_text("config = 5\n")
    (directory / "noconfig.py").write_text("x = 1\n")
    repo.load_directory(directory)
    repo.load_directory(tmp_path / "absent")
    assert repo.get("one.k") == "v" and not repo.has("_skipped") and not repo.has("notdict") and not repo.has("noconfig")


async def test_database_manager_helpers(app, client):
    db = app.make("db")
    from app.models.user import User

    await User.create({"name": "M", "email": "m@example.com", "password": "x"})
    assert (await db.select("SELECT name FROM users"))[0]["name"] == "M"
    assert (await db.select_one("SELECT name FROM users WHERE email = ?", ["m@example.com"]))["name"] == "M" and await db.select_one("SELECT name FROM users WHERE email = ?", ["none"]) is None
    assert await db.scalar("SELECT COUNT(*) FROM users") == 1 and await db.scalar("SELECT name FROM users WHERE 1 = 0") is None
    seen = []
    async with db.transaction():
        seen.append("ctx")
    assert await db.transaction(lambda: "no-args") == "no-args"

    async def with_conn(conn):
        return conn is not None

    assert await db.transaction(with_conn) is True
    await db.disconnect()
    await db.connect()
    await db.connect(app.make("config").get("database.default"))
