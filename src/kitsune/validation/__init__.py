"""Validation. Heavy modules load lazily to keep imports cycle-free."""

from kitsune.validation.exceptions import ValidationException
from kitsune.validation.message_bag import MessageBag

__all__ = ["FormRequest", "MessageBag", "Password", "Rule", "ValidationException", "Validator"]


def __getattr__(name: str):
    if name == "Validator":
        from kitsune.validation.validator import Validator
        return Validator
    if name in ("Rule", "Password"):
        from kitsune.validation import rule_objects
        return getattr(rule_objects, name)
    if name == "FormRequest":
        from kitsune.validation.form_request import FormRequest
        return FormRequest
    raise AttributeError(name)
