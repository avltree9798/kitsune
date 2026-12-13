"""Splitting a Blade template into text, echoes, comments, directives and component tags (the grammar, not what any of it means)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from kitsune.view.blade.errors import BladeSyntaxError

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
WORD = re.compile(r"\w")
CLOSERS = {"show", "stop", "append", "overwrite", "parent", "break", "case", "default", "continue", "empty"}       # directives that end or continue a block may follow text directly
QUOTES = ("'", '"')


@dataclass
class Token:
    kind: str                  # text | echo | raw | directive | php | tag
    value: str = ""            # the text, the expression, the directive name
    args: str | None = None    # a directive's parenthesised arguments, without the parentheses
    line: int = 0
    extra: dict[str, Any] = field(default_factory=dict)


def skip_string(src: str, i: int) -> int:
    """``src[i]`` opens a string literal: the index just past its end (honouring escapes and triple quotes)."""
    quote = src[i]
    triple = src.startswith(quote * 3, i)
    end = quote * 3 if triple else quote
    i += 3 if triple else 1
    while i < len(src):
        if src[i] == "\\":
            i += 2
            continue
        if src.startswith(end, i):
            return i + len(end)
        i += 1
    return len(src)


def read_balanced(src: str, i: int, open_: str = "(", close: str = ")") -> int:
    """``src[i]`` is an opening bracket: the index of its matching closer, or -1."""
    depth = 0
    while i < len(src):
        c = src[i]
        if c in QUOTES:
            i = skip_string(src, i)
            continue
        if c == open_:
            depth += 1
        elif c == close:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def find_closer(src: str, i: int, closer: str) -> int:
    """Where an echo ends: ``closer`` at bracket depth zero, outside strings. -1 when there is none."""
    depth = 0
    while i < len(src):
        c = src[i]
        if c in QUOTES:
            i = skip_string(src, i)
            continue
        if depth == 0 and src.startswith(closer, i):
            return i
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        i += 1
    return -1


class Scanner:
    def __init__(self, source: str, name: str, directives: set[str], components: bool = True) -> None:
        self.src, self.name, self.directives, self.components = source, name, directives, components
        self.tokens: list[Token] = []
        self.text: list[str] = []
        self.i = 0
        self.line = 1
        self.last_end = -1                                     # where the previous directive ended: @a@b is two directives, user@example.com is not

    def error(self, message: str) -> BladeSyntaxError:
        return BladeSyntaxError(message, self.name, self.line)

    def _flush(self) -> None:
        if self.text:
            self.tokens.append(Token("text", "".join(self.text), line=self.line - "".join(self.text).count("\n")))
            self.text = []

    def _emit(self, token: Token) -> None:
        self._flush()
        self.tokens.append(token)

    def _advance(self, to: int) -> str:
        chunk = self.src[self.i:to]
        self.line += chunk.count("\n")
        self.i = to
        return chunk

    def scan(self) -> list[Token]:
        src, n = self.src, len(self.src)
        while self.i < n:
            i = self.i
            if src.startswith("{{--", i):
                end = src.find("--}}", i + 4)
                if end < 0:
                    raise self.error("Unterminated comment: {{-- is never closed by --}}")
                self._advance(end + 4)
            elif src.startswith("@{{", i):                      # an echo for a JavaScript framework to handle: the braces survive, the @ does not
                end = find_closer(src, i + 3, "}}")
                end = n if end < 0 else end + 2
                self.text.append(self._advance(end)[1:])
            elif src.startswith("{!!", i):
                end = find_closer(src, i + 3, "!!}")
                if end < 0:
                    raise self.error("Unterminated echo: {!! is never closed by !!}")
                line = self.line
                self._advance(end + 3)
                self._emit(Token("raw", src[i + 3:end].strip(), line=line))
            elif src.startswith("{{", i):
                end = find_closer(src, i + 2, "}}")
                if end < 0:
                    raise self.error("Unterminated echo: {{ is never closed by }}")
                line = self.line
                self._advance(end + 2)
                self._emit(Token("echo", src[i + 2:end].strip(), line=line))
            elif src[i] == "@":
                self._at()
            elif self.components and src.startswith(("<x-", "</x-", "<x:", "<livewire:"), i):
                self._tag()
            else:
                nxt = min((p for p in (src.find("{", i + 1), src.find("@", i + 1), src.find("<", i + 1)) if p >= 0), default=n)
                self.text.append(self._advance(nxt))
        self._flush()
        return self.tokens

    # -- @directives ---------------------------------------------------------------------------------------------------------------------------------
    def _at(self) -> None:
        src, i = self.src, self.i
        if src.startswith("@@", i):
            self.text.append("@")
            self._advance(i + 2)
            return
        match = NAME.match(src, i + 1)
        before = src[i - 1] if i else ""
        if match is None or (WORD.match(before) and i != self.last_end and not match.group(0).startswith(("end", "else")) and match.group(0) not in CLOSERS) or match.group(0) not in self.directives:       # an e-mail address, a CSS at-rule...: just text
            self.text.append(self._advance(i + 1))
            return
        name, j, line = match.group(0), match.end(), self.line
        if name == "verbatim":
            end = src.find("@endverbatim", j)
            if end < 0:
                raise self.error("@verbatim is never closed by @endverbatim")
            body = src[j:end]
            self._advance(end + len("@endverbatim"))
            self.text.append(body)
            return
        if name == "php" and not self._is_inline(j):
            end = src.find("@endphp", j)
            if end < 0:
                raise self.error("@php is never closed by @endphp")
            body = src[j:end]
            self._advance(end + len("@endphp"))
            self.last_end = self.i
            self._emit(Token("php", body, line=line))
            return
        k = j
        while k < len(src) and src[k] in " \t":
            k += 1
        args: str | None = None
        if k < len(src) and src[k] == "(":
            close = read_balanced(src, k)
            if close < 0:
                raise self.error(f"The parentheses of @{name} are never closed")
            args = src[k + 1:close]
            j = close + 1
        self._advance(j)
        self.last_end = j
        self._emit(Token("directive", name, args, line))

    def _is_inline(self, j: int) -> bool:
        k = j
        while k < len(self.src) and self.src[k] in " \t":
            k += 1
        return k < len(self.src) and self.src[k] == "("

    # -- <x-components> ------------------------------------------------------------------------------------------------------------------------------
    def _tag(self) -> None:
        src, i = self.src, self.i
        line = self.line
        if src.startswith("</x-", i):
            end = src.find(">", i)
            if end < 0:
                raise self.error("A closing component tag is never closed by >")
            name = src[i + 4:end].strip()
            self._advance(end + 1)
            self._emit(Token("tag", name, line=line, extra={"closing": True}))
            return
        livewire = src.startswith("<livewire:", i)
        j = i + (10 if livewire else 3)
        match = re.compile(r"[A-Za-z0-9_.:\-]+").match(src, j)
        if match is None:
            self.text.append(self._advance(i + 1))
            return
        name, j = ("livewire:" if livewire else "") + match.group(0), match.end()
        attributes, j = self._attributes(j)
        self_closing = src.startswith("/>", j)
        if not self_closing and not src.startswith(">", j):
            raise self.error(f"The tag <x-{name} is never closed by >")
        self._advance(j + (2 if self_closing else 1))
        self._emit(Token("tag", name, line=line, extra={"closing": False, "self_closing": self_closing, "attributes": attributes}))

    def _attributes(self, j: int) -> tuple[list[tuple[str, str | None]], int]:
        """``name="v"``, ``:name="expr"``, ``name='v'``, bare ``name`` and ``{{ expr }}`` attribute values, in order."""
        src, attributes = self.src, []
        pattern = re.compile(r"\s*([:@A-Za-z_][^\s=/>]*)")
        while True:
            while j < len(src) and src[j].isspace():
                j += 1
            if src.startswith(("/>", ">"), j) or j >= len(src):
                return attributes, j
            match = pattern.match(src, j)
            if match is None:
                raise self.error("A component tag has an attribute it cannot read")
            key, j = match.group(1), match.end()
            if j < len(src) and src[j] == "=":
                j += 1
                if src[j] in QUOTES:
                    end = src.find(src[j], j + 1)
                    if end < 0:
                        raise self.error(f"The value of the attribute [{key}] is never closed")
                    attributes.append((key, src[j:end + 1]))
                    j = end + 1
                else:
                    end = j
                    while end < len(src) and not src[end].isspace() and src[end] not in "/>":
                        end += 1
                    attributes.append((key, src[j:end]))
                    j = end
            else:
                attributes.append((key, None))
