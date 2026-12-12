"""The service container: bindings, singletons, aliases and auto-wiring."""
from typing import Any, Optional

import pytest

from kitsune.container import BindingResolutionError, Container


class Engine:
    pass


class Car:
    def __init__(self, engine: Engine, wheels: int = 4) -> None:
        self.engine, self.wheels = engine, wheels


def test_auto_wires_constructor_dependencies_by_type_hint():
    car = Container().make(Car)
    assert isinstance(car.engine, Engine) and car.wheels == 4


def test_singleton_returns_the_same_instance_and_bind_a_new_one():
    c = Container()
    c.singleton("engine", Engine)
    assert c.make("engine") is c.make("engine")
    c.bind("fresh", Engine)
    assert c.make("fresh") is not c.make("fresh")


def test_bind_accepts_class_factory_or_literal():
    c = Container()
    c.bind("lit", 5)
    c.bind("fac", lambda container: Engine())
    assert c.make("lit") == 5 and isinstance(c.make("fac"), Engine)


def test_aliases_extend_and_resolving_callbacks():
    c = Container()
    c.singleton("engine", Engine)
    c.alias("engine", Engine)
    c.extend("engine", lambda e, _c: setattr(e, "tuned", True) or e)
    seen = []
    c.resolving("engine", lambda e, _c: seen.append(e))
    assert c.make(Engine).tuned is True and seen


def test_typing_any_parameters_resolve_by_name_not_by_type():
    class NeedsApp:
        def __init__(self, app: Any) -> None:
            self.app = app

    c = Container()
    c.instance("app", "the-app")
    assert c.make(NeedsApp).app == "the-app"


def test_optional_annotations_are_unwrapped_and_defaults_used():
    class Maybe:
        def __init__(self, engine: Optional[Engine] = None, label: str = "x") -> None:
            self.engine, self.label = engine, label

    m = Container().make(Maybe)
    assert isinstance(m.engine, Engine) and m.label == "x"


def test_call_resolves_function_arguments_from_params_then_container():
    def drive(car: Car, speed: int) -> tuple:
        return car.wheels, speed

    assert Container().call(drive, {"speed": 9}) == (4, 9)


def test_unresolvable_dependency_raises_a_clear_error():
    class Needs:
        def __init__(self, mystery: str) -> None:
            pass

    with pytest.raises(BindingResolutionError, match="mystery"):
        Container().make(Needs)
    with pytest.raises(BindingResolutionError):
        Container().make("not-bound")
