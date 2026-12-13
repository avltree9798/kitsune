from __future__ import annotations


class BladeError(Exception):
    """Base class for everything that goes wrong compiling or rendering a Blade template."""


class BladeSyntaxError(BladeError):
    def __init__(self, message: str, template: str = "", line: int = 0) -> None:
        super().__init__(f"{message} (template [{template}] line {line})" if template else message)
        self.template, self.line = template, line


class BladeRenderError(BladeError):
    def __init__(self, message: str, template: str = "", line: int = 0) -> None:
        super().__init__(f"{message} (view [{template}] line {line})" if line else message)
        self.template, self.line = template, line


class UndefinedVariable(BladeError, NameError):
    pass
