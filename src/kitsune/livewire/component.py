"""``Component``: server-side state and behaviour for a piece of a page that updates without a reload. Public attributes are the state, public methods are the actions
the browser may call, ``render()`` names the view."""

from __future__ import annotations

import copy
import inspect
import typing
from typing import Any, ClassVar

from kitsune.support.str import Str
from kitsune.validation.exceptions import ValidationException
from kitsune.validation.message_bag import MessageBag

RESERVED = {"locked", "listeners", "lazy", "layout", "rules", "messages", "validation_attributes"}
DEFAULTS: dict[Any, Any] = {int: 0, float: 0.0, str: "", bool: False, list: list, dict: dict}


def on(*events: str) -> Any:
    """``@on("post-created")``: run this method when the event is dispatched anywhere on the page."""
    def mark(method: Any) -> Any:
        method._livewire_events = (*getattr(method, "_livewire_events", ()), *events)
        return method

    return mark


def computed(method: Any) -> Any:
    """A property derived from state, available to the view by name (and cached for one render)."""
    method._livewire_computed = True
    return method


class Component:
    locked: ClassVar[list[str]] = []                     # properties the browser may read but never set
    listeners: ClassVar[dict[str, str]] = {}             # event -> method name (``@on`` adds to these)
    lazy: ClassVar[bool] = False                         # render a placeholder first and the real thing once the page has loaded

    def __init__(self) -> None:
        self._id = ""
        self._name = ""
        self._app: Any = None
        self._errors = MessageBag()
        self._dispatches: list[dict[str, Any]] = []
        self._redirect: str | None = None
        self._skip_render = False
        self._scripts: list[str] = []
        self._children: dict[str, dict[str, str]] = {}
        self._seen_children: set[str] = set()
        self._computed: dict[str, Any] = {}
        for name, default in self.property_defaults().items():
            setattr(self, name, default() if callable(default) and default in (list, dict) else copy.deepcopy(default))

    # -- what is state ---------------------------------------------------------------------------------------------------------------------------------
    @classmethod
    def property_defaults(cls) -> dict[str, Any]:
        hints: dict[str, Any] = {}
        for klass in reversed(cls.__mro__):
            if klass is not object and klass is not Component and "__annotations__" in vars(klass):
                try:
                    hints.update(typing.get_type_hints(klass))
                except Exception:
                    hints.update(vars(klass)["__annotations__"])
        defaults: dict[str, Any] = {}
        for name, hint in hints.items():
            if name.startswith("_") or name in RESERVED or typing.get_origin(hint) is typing.ClassVar:
                continue
            default = getattr(cls, name, ...)
            if default is ...:
                base = typing.get_origin(hint) or hint
                default = DEFAULTS.get(base)
            defaults[name] = default
        for klass in cls.__mro__:
            if klass is Component or klass is object:
                continue
            for name, value in vars(klass).items():
                if not name.startswith("_") and name not in RESERVED and name not in defaults and not callable(value) and not isinstance(value, (property, staticmethod, classmethod)) \
                        and not isinstance(value, type) and not hasattr(value, "_livewire_computed"):
                    defaults[name] = value
        return defaults

    @classmethod
    def hints(cls) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for klass in reversed(cls.__mro__):
            if klass is not object and "__annotations__" in vars(klass):
                try:
                    out.update(typing.get_type_hints(klass))
                except Exception:
                    pass
        return out

    def public_state(self) -> dict[str, Any]:
        names = list(self.property_defaults())
        names += [k for k in self.__dict__ if not k.startswith("_") and k not in names and not callable(self.__dict__[k])]
        return {name: getattr(self, name) for name in names}

    @classmethod
    def action_names(cls) -> set[str]:
        """Public methods of the subclass: what the browser is allowed to call."""
        reserved = {n for n in dir(Component) if not n.startswith("_")} | {"mount", "render", "placeholder", "boot", "booted", "hydrate", "dehydrate", "updating", "updated"}
        return {n for n, m in inspect.getmembers(cls, predicate=inspect.isfunction) if not n.startswith("_") and n not in reserved and not hasattr(m, "_livewire_computed")
                and not n.startswith(("updating_", "updated_"))}

    @classmethod
    def event_listeners(cls) -> dict[str, str]:
        found = dict(cls.listeners)
        for name, method in inspect.getmembers(cls, predicate=inspect.isfunction):
            for event in getattr(method, "_livewire_events", ()):
                found[event] = name
        return found

    # -- tools for actions -------------------------------------------------------------------------------------------------------------------------------
    def dispatch(self, event: str, to: str | None = None, **parameters: Any) -> None:
        """Tell the page (or just component ``to``) that ``event`` happened."""
        self._dispatches.append({"name": event, "params": parameters, **({"to": to} if to else {})})

    def redirect(self, url: str) -> None:
        self._redirect = url
        self._skip_render = True

    def skip_render(self) -> None:
        self._skip_render = True

    def js(self, code: str) -> None:
        """JavaScript for the browser to run once this update has been applied."""
        self._scripts.append(code)

    def reset(self, *names: str) -> None:
        defaults = self.property_defaults()
        for name in names or list(defaults):
            if name in defaults:
                default = defaults[name]
                setattr(self, name, default() if default in (list, dict) else copy.deepcopy(default))

    def pull(self, name: str) -> Any:
        value = getattr(self, name)
        self.reset(name)
        return value

    def fill(self, values: dict[str, Any]) -> None:
        for name, value in values.items():
            setattr(self, name, value)

    @property
    def errors(self) -> MessageBag:
        return self._errors

    def add_error(self, field: str, message: str) -> None:
        self._errors.add(field, message)

    def reset_validation(self, *fields: str) -> None:
        if not fields:
            self._errors = MessageBag()
            return
        self._errors = MessageBag({k: v for k, v in self._errors.to_dict().items() if k not in fields})

    resetValidation = reset_validation

    async def validate(self, rules: dict[str, Any] | None = None, messages: dict[str, str] | None = None, attributes: dict[str, str] | None = None) -> dict[str, Any]:
        """Check the public state against ``rules`` (default: ``self.rules``). On failure the errors are shown by the view and the action stops."""
        from kitsune.validation.validator import Validator

        rules = rules if rules is not None else getattr(self, "rules", {})
        self._errors = MessageBag()
        data = self.public_state()
        try:
            return await Validator(data, rules, messages, attributes, app=self._app).validate()
        except ValidationException as exc:
            self._errors = exc.errors
            raise

    async def validate_only(self, field: str, rules: dict[str, Any] | None = None) -> dict[str, Any]:
        rules = rules if rules is not None else getattr(self, "rules", {})
        scoped = {k: v for k, v in rules.items() if k == field or k.startswith(field + ".")}
        previous = self._errors
        try:
            return await self.validate(scoped)
        except ValidationException as exc:
            remaining = {k: v for k, v in previous.to_dict().items() if k != field}
            self._errors = MessageBag({**remaining, **exc.errors.to_dict()})
            raise

    # -- defaults for the lifecycle ----------------------------------------------------------------------------------------------------------------------
    def render(self) -> Any:
        return f"livewire.{self._name}"

    def placeholder(self) -> str:
        return "<div></div>"

    @property
    def component_name(self) -> str:
        return self._name

    @staticmethod
    def kebab(cls_name: str) -> str:
        return Str.kebab(cls_name)


class WithPagination:
    """Mixin: ``page`` is state, ``next_page()`` and friends are actions, ``paginate(query)`` builds the paginator for the current page."""

    page: int = 1

    async def paginate(self, query: Any, per_page: int = 15) -> Any:
        from kitsune.pagination import LengthAwarePaginator

        total = await query.count()
        last = max(1, -(-total // per_page))
        self.page = min(max(1, self.page), last)
        items = await query.offset((self.page - 1) * per_page).limit(per_page).get()
        return LengthAwarePaginator(items, total, per_page, self.page, "", {}, "page")

    def next_page(self) -> None:
        self.page += 1

    def previous_page(self) -> None:
        self.page = max(1, self.page - 1)

    def go_to_page(self, page: int) -> None:
        self.page = max(1, int(page))

    def reset_page(self) -> None:
        self.page = 1
