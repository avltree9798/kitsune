from __future__ import annotations

from kitsune.validation.message_bag import MessageBag


class ValidationException(Exception):
    """Raised when validation fails. ``errors`` is a MessageBag."""

    def __init__(self, errors: MessageBag | dict[str, list[str]], status: int = 422, redirect_to: str | None = None, error_bag: str = "default") -> None:
        self.errors = errors if isinstance(errors, MessageBag) else MessageBag(errors)
        self.status = status
        self.redirect_to = redirect_to
        self.error_bag = error_bag
        super().__init__(self.summary())

    @classmethod
    def with_messages(cls, messages: dict[str, str | list[str]]) -> "ValidationException":
        bag = MessageBag()
        for key, msgs in messages.items():
            for m in ([msgs] if isinstance(msgs, str) else msgs):
                bag.add(key, m)
        return cls(bag)

    def summary(self) -> str:
        msgs = self.errors.all()
        if not msgs:
            return "The given data was invalid."
        extra = len(msgs) - 1
        if extra <= 0:
            return msgs[0]
        return f"{msgs[0]} (and {extra} more error{'s' if extra > 1 else ''})"
