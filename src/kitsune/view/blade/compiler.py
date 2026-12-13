"""Blade, compiled to Python. A template becomes a function that appends to a list and is cached as source; expressions are plain Python (``{{ user.name }}``,
``@foreach(items as item)``), and the only thing that is not is the directive and echo syntax around them."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from kitsune.view.blade.errors import BladeSyntaxError
from kitsune.view.blade.scanner import Scanner, Token

COMPILER_VERSION = 3
DIRECTIVES: dict[str, str] = {}              # template name -> method name


def directive(*names: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def register(method: Callable[..., Any]) -> Callable[..., Any]:
        for name in names:
            DIRECTIVES[name] = method.__name__
        return method

    return register


@dataclass
class Block:
    kind: str
    line: int
    info: dict[str, Any] = field(default_factory=dict)


@dataclass
class Compiled:
    name: str
    source: str                                  # Python source of ``__render``
    lines: dict[int, int]                        # generated line -> template line
    props: list[tuple[str, str | None]] = field(default_factory=list)
    aware: list[tuple[str, str | None]] = field(default_factory=list)


class BladeCompiler:
    def __init__(self, custom_directives: dict[str, Callable[..., str]] | None = None, custom_ifs: set[str] | None = None) -> None:
        self.custom_directives = custom_directives or {}
        self.custom_ifs = custom_ifs or set()
        self.reset("")

    def reset(self, name: str) -> None:
        self.name = name
        self.body: list[tuple[str, int]] = []
        self.level = 1
        self.blocks: list[Block] = []
        self.counter = 0
        self.token: Token = Token("text")
        self.loop_stack: list[int] = []
        self.props: list[tuple[str, str | None]] = []
        self.aware: list[tuple[str, str | None]] = []
        self.extends_seen = False

    # -- helpers for directives -----------------------------------------------------------------------------------------------------------------------
    def known(self) -> set[str]:
        names = set(DIRECTIVES) | set(self.custom_directives) | {"verbatim", "endverbatim", "endphp"}
        for custom in self.custom_ifs:
            names.update({custom, f"else{custom}", f"end{custom}"})
        return names

    def error(self, message: str) -> BladeSyntaxError:
        return BladeSyntaxError(message, self.name, self.token.line)

    def emit(self, code: str) -> None:
        for part in code.split("\n"):
            self.body.append(("    " * self.level + part, self.token.line))

    def uid(self) -> int:
        self.counter += 1
        return self.counter

    def push(self, kind: str, **info: Any) -> Block:
        block = Block(kind, self.token.line, info)
        self.blocks.append(block)
        return block

    def pop(self, *kinds: str) -> Block:
        if not self.blocks or self.blocks[-1].kind not in kinds:
            expected = " or ".join(f"@{k}" for k in kinds)
            found = f"@{self.blocks[-1].kind}" if self.blocks else "nothing"
            raise self.error(f"@end{self.token.value[3:] or self.token.value} does not match {found}; expected the end of {expected}")
        return self.blocks.pop()

    def top(self, *kinds: str) -> Block:
        if not self.blocks or self.blocks[-1].kind not in kinds:
            raise self.error(f"@{self.token.value} is not valid here")
        return self.blocks[-1]

    def open_block(self, header: str, kind: str, **info: Any) -> Block:
        self.emit(header)
        self.level += 1
        self.emit("pass")
        return self.push(kind, **info)

    def close_block(self, *kinds: str) -> Block:
        block = self.pop(*kinds)
        self.level -= 1
        return block

    def branch(self, header: str, *kinds: str) -> None:
        self.top(*kinds)
        self.level -= 1
        self.emit(header)
        self.level += 1
        self.emit("pass")

    def expr(self, args: str | None, what: str = "expression") -> str:
        if args is None or not args.strip():
            raise self.error(f"@{self.token.value} needs a {what} in parentheses")
        text = args.strip()
        try:
            ast.parse(f"({text})", mode="eval")
        except SyntaxError as exc:
            raise self.error(f"Invalid Python in @{self.token.value}({text}): {exc.msg}") from None
        return text

    def pieces(self, args: str | None) -> list[str]:
        """The top-level comma-separated parts of a directive's arguments, each checked as Python."""
        if args is None or not args.strip():
            return []
        try:
            tree = ast.parse(f"__f({args})", mode="eval")
        except SyntaxError as exc:
            raise self.error(f"Invalid arguments for @{self.token.value}: {exc.msg}") from None
        call = tree.body
        assert isinstance(call, ast.Call)
        return [ast.get_source_segment(f"__f({args})", node) or "" for node in call.args]

    def output(self, expression: str) -> None:
        self.emit(f"__out.append({expression})")

    # -- compile ---------------------------------------------------------------------------------------------------------------------------------------
    def compile(self, source: str, name: str) -> Compiled:
        self.reset(name)
        tokens = Scanner(source, name, self.known()).scan()
        text_buffer: list[str] = []

        def flush_text(line: int) -> None:
            if text_buffer:
                self.token = Token("text", line=line)
                self.emit(f"__out.append({''.join(text_buffer)!r})")
                text_buffer.clear()

        position = 0
        while position < len(tokens):
            token = tokens[position]
            self.token = token
            position += 1
            if token.kind == "text":
                text_buffer.append(token.value)
                continue
            flush_text(token.line)
            self.token = token
            if token.kind in ("echo", "raw"):
                if not token.value:
                    raise self.error("An echo needs an expression")
                expression = self.expr(token.value, "expression")
                self.output(f"__rt.e({expression})" if token.kind == "echo" else f"__rt.s({expression})")
            elif token.kind == "php":
                self.emit_python(token.value)
            elif token.kind == "directive":
                self.dispatch(token)
            else:
                self.tag(token)
        flush_text(tokens[-1].line if tokens else 1)
        if self.blocks:
            block = self.blocks[-1]
            raise BladeSyntaxError(f"@{block.kind} is never closed", name, block.line)
        return self.finish()

    def finish(self) -> Compiled:
        body = [line for line, _ in self.body]
        names = self.free_names("def __probe(__out):\n" + "\n".join(body))
        prelude = [f"    {n} = __lookup({n!r})" for n in sorted(names)]
        header = ["def __render(__rt, __data, __lookup):", *prelude, "    __out = []"]
        mapping = {len(header) + index + 1: template_line for index, (_, template_line) in enumerate(self.body)}
        return Compiled(self.name, "\n".join([*header, *body, "    return ''.join(__out)"]) + "\n", mapping, self.props, self.aware)

    @staticmethod
    def free_names(source: str) -> set[str]:
        tree = ast.parse(source)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and not n.id.startswith("__")}
        return names - {"__out"}

    def emit_python(self, code: str) -> None:
        import textwrap

        code = textwrap.dedent(code).strip("\n")
        if not code.strip():
            return
        try:
            ast.parse(code)
        except SyntaxError as exc:
            raise self.error(f"Invalid Python: {exc.msg}") from None
        self.emit(code)

    # -- dispatch ---------------------------------------------------------------------------------------------------------------------------------------
    def dispatch(self, token: Token) -> None:
        name, args = token.value, token.args
        for custom in self.custom_ifs:
            if name == custom:
                self.open_block(f"if __rt.custom_if({custom!r}, {self.args_tuple(args)}):", "custom_if", name=custom)
                return
            if name == f"else{custom}":
                self.branch(f"elif __rt.custom_if({custom!r}, {self.args_tuple(args)}):", "custom_if")
                return
            if name == f"end{custom}":
                self.close_block("custom_if")
                return
        if name in self.custom_directives:
            code = self.custom_directives[name](args.strip() if args else args)
            if code:
                self.emit_python(code)
            return
        getattr(self, DIRECTIVES[name])(args)

    def args_tuple(self, args: str | None) -> str:
        return f"({', '.join(self.pieces(args))}{',' if args and len(self.pieces(args)) == 1 else ''})"

    # ====== components =============================================================================================================================
    def attribute_code(self, attributes: list[tuple[str, str | None]]) -> str:
        """``{'type': 'error', 'message': msg, 'required': True}``: ``:name="expr"`` is Python, ``name="text"`` a string, a bare ``name`` is True."""
        items = []
        for key, raw in attributes:
            if key.startswith("::"):
                items.append(f"{key[1:]!r}: {self._text(raw)!r}")
            elif key.startswith(":"):
                if raw is None:
                    raise self.error(f"The bound attribute [{key}] needs a value")
                items.append(f"{key[1:]!r}: ({self.expr(self._text(raw), 'attribute value')})")
            elif raw is None:
                items.append(f"{key!r}: True")
            else:
                items.append(f"{key!r}: {self._text(raw)!r}")
        return "{" + ", ".join(items) + "}"

    @staticmethod
    def _text(raw: str | None) -> str:
        if raw is None:
            return ""
        return raw[1:-1] if len(raw) >= 2 and raw[0] in "'\"" and raw[-1] == raw[0] else raw

    def tag(self, token: Token) -> None:
        name = token.value
        if token.extra["closing"]:
            self.close_tag(name)
            return
        attributes = token.extra["attributes"]
        if name.startswith("livewire:"):
            if not token.extra["self_closing"]:
                raise self.error(f"<{name}> must be self-closing: <{name} />")
            self.output(f"__rt.livewire({name[9:]!r}, {self.attribute_code(attributes)})")
            return
        if name.startswith("slot:") or name == "slot":
            slot_name = name[5:] if name.startswith("slot:") else next((self._text(v) for k, v in attributes if k == "name"), None)
            if not slot_name:
                raise self.error("<x-slot> needs a name: <x-slot:title> or <x-slot name=\"title\">")
            if not any(b.kind == "component" for b in self.blocks) or self.blocks[-1].kind != "component":
                raise self.error("<x-slot> is only valid directly inside a component")
            if token.extra["self_closing"]:
                raise self.error("<x-slot> cannot be self-closing")
            var = f"__sl{self.uid()}"
            self.emit(f"def {var}():")
            self.level += 1
            self.emit("__out = []")
            rest = [(k, v) for k, v in attributes if k != "name"]
            self.push("slot", var=var, slot=slot_name, attributes=self.attribute_code(rest), tag=name)
            return
        resolved = name
        attrs = self.attribute_code(attributes)
        if token.extra["self_closing"]:
            self.output(f"__rt.component({resolved!r}, {attrs})")
            return
        var = f"__cm{self.uid()}"
        self.emit(f"def {var}():")
        self.level += 1
        self.emit("__out = []")
        self.emit("__slots = {}")
        self.push("component", var=var, component=resolved, attributes=attrs)

    def close_tag(self, name: str) -> None:
        if name.startswith("slot") and (name == "slot" or name.startswith("slot:")):
            block = self.pop("slot")
            self.emit("return ''.join(__out)")
            self.level -= 1
            self.emit(f"__slots[{block.info['slot']!r}] = __rt.slot({block.info['var']}(), {block.info['attributes']})")
            return
        block = self.pop("component")
        if block.info["component"] != name:
            raise self.error(f"</x-{name}> does not match <x-{block.info['component']}>")
        self.emit("return ''.join(__out), __slots")
        self.level -= 1
        self.output(f"__rt.component_call({name!r}, {block.info['attributes']}, {block.info['var']})")

    # ====== conditionals ==========================================================================================================================
    @directive("if")
    def d_if(self, args: str | None) -> None:
        self.open_block(f"if {self.expr(args)}:", "if")

    @directive("elseif")
    def d_elseif(self, args: str | None) -> None:
        self.branch(f"elif {self.expr(args)}:", "if", "unless")

    @directive("else")
    def d_else(self, args: str | None) -> None:
        self.branch("else:", "if", "unless", "isset", "empty", "auth", "guest", "can", "cannot", "canany", "env", "has_section", "section_missing", "error", "session", "custom_if")

    @directive("endif")
    def d_endif(self, args: str | None) -> None:
        self.close_block("if", "has_section", "section_missing")

    @directive("unless")
    def d_unless(self, args: str | None) -> None:
        self.open_block(f"if not ({self.expr(args)}):", "unless")

    @directive("endunless")
    def d_endunless(self, args: str | None) -> None:
        self.close_block("unless")

    @directive("isset")
    def d_isset(self, args: str | None) -> None:
        self.open_block(f"if __rt.isset(lambda: ({self.expr(args)})):", "isset")

    @directive("endisset")
    def d_endisset(self, args: str | None) -> None:
        self.close_block("isset")

    @directive("empty")
    def d_empty(self, args: str | None) -> None:
        if args is None:                                       # inside @forelse: the branch for when there was nothing to loop over
            block = self.top("forelse")
            self.level -= 1
            self.emit(f"if {block.info['var']}.empty:")
            self.level += 1
            self.emit("pass")
            block.info["in_empty"] = True
            self.leave_loop(block)
            return
        self.open_block(f"if __rt.empty(lambda: ({self.expr(args)})):", "empty")

    @directive("endempty")
    def d_endempty(self, args: str | None) -> None:
        self.close_block("empty")

    @directive("hasSection")
    def d_has_section(self, args: str | None) -> None:
        self.open_block(f"if __rt.has_section({self.expr(args)}):", "has_section")

    @directive("sectionMissing")
    def d_section_missing(self, args: str | None) -> None:
        self.open_block(f"if not __rt.has_section({self.expr(args)}):", "section_missing")

    @directive("auth")
    def d_auth(self, args: str | None) -> None:
        self.open_block(f"if __rt.auth_check({args.strip() if args else 'None'}):", "auth")

    @directive("elseauth")
    def d_elseauth(self, args: str | None) -> None:
        self.branch(f"elif __rt.auth_check({args.strip() if args else 'None'}):", "auth", "guest")

    @directive("endauth")
    def d_endauth(self, args: str | None) -> None:
        self.close_block("auth")

    @directive("guest")
    def d_guest(self, args: str | None) -> None:
        self.open_block(f"if not __rt.auth_check({args.strip() if args else 'None'}):", "guest")

    @directive("elseguest")
    def d_elseguest(self, args: str | None) -> None:
        self.branch(f"elif not __rt.auth_check({args.strip() if args else 'None'}):", "auth", "guest")

    @directive("endguest")
    def d_endguest(self, args: str | None) -> None:
        self.close_block("guest")

    @directive("can")
    def d_can(self, args: str | None) -> None:
        self.open_block(f"if __rt.can({self.expr(args)}):", "can")

    @directive("elsecan")
    def d_elsecan(self, args: str | None) -> None:
        self.branch(f"elif __rt.can({self.expr(args)}):", "can", "cannot", "canany")

    @directive("endcan")
    def d_endcan(self, args: str | None) -> None:
        self.close_block("can")

    @directive("cannot")
    def d_cannot(self, args: str | None) -> None:
        self.open_block(f"if not __rt.can({self.expr(args)}):", "cannot")

    @directive("elsecannot")
    def d_elsecannot(self, args: str | None) -> None:
        self.branch(f"elif not __rt.can({self.expr(args)}):", "can", "cannot", "canany")

    @directive("endcannot")
    def d_endcannot(self, args: str | None) -> None:
        self.close_block("cannot")

    @directive("canany")
    def d_canany(self, args: str | None) -> None:
        self.open_block(f"if __rt.canany({self.expr(args)}):", "canany")

    @directive("elsecanany")
    def d_elsecanany(self, args: str | None) -> None:
        self.branch(f"elif __rt.canany({self.expr(args)}):", "can", "cannot", "canany")

    @directive("endcanany")
    def d_endcanany(self, args: str | None) -> None:
        self.close_block("canany")

    @directive("env")
    def d_env(self, args: str | None) -> None:
        self.open_block(f"if __rt.environment({self.expr(args)}):", "env")

    @directive("endenv")
    def d_endenv(self, args: str | None) -> None:
        self.close_block("env")

    @directive("production")
    def d_production(self, args: str | None) -> None:
        self.open_block("if __rt.environment('production'):", "env")

    @directive("endproduction")
    def d_endproduction(self, args: str | None) -> None:
        self.close_block("env")

    @directive("error")
    def d_error(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not pieces:
            raise self.error("@error needs the name of a field")
        self.emit(f"message = __rt.error({', '.join(pieces)})")
        self.open_block("if message:", "error")

    @directive("enderror")
    def d_enderror(self, args: str | None) -> None:
        self.close_block("error")

    @directive("session")
    def d_session(self, args: str | None) -> None:
        self.emit(f"value = __rt.session({self.expr(args)})")
        self.open_block("if value is not None:", "session")

    @directive("endsession")
    def d_endsession(self, args: str | None) -> None:
        self.close_block("session")

    # ====== switch =================================================================================================================================
    @directive("switch")
    def d_switch(self, args: str | None) -> None:
        name = f"__sw{self.uid()}"
        self.emit(f"{name} = {self.expr(args)}")
        self.push("switch", var=name, cases=0)

    @directive("case")
    def d_case(self, args: str | None) -> None:
        parts = self.pieces(args)
        if not parts:
            raise self.error("@case needs a value")
        block = self.blocks[-1] if self.blocks and self.blocks[-1].kind in ("switch", "case") else None
        if block is None:
            raise self.error("@case is only valid inside @switch")
        if block.kind == "case":
            self.level -= 1
            self.blocks.pop()
            block = self.blocks[-1]
        test = f"{block.info['var']} in ({', '.join(parts)},)"
        block.info["cases"] += 1
        self.emit(f"{'if' if block.info['cases'] == 1 else 'elif'} {test}:")
        self.level += 1
        self.emit("pass")
        self.push("case", var=block.info["var"])

    @directive("default")
    def d_default(self, args: str | None) -> None:
        if not self.blocks or self.blocks[-1].kind not in ("switch", "case"):
            raise self.error("@default is only valid inside @switch")
        if self.blocks[-1].kind == "case":
            self.level -= 1
            self.blocks.pop()
        self.emit("else:" if self.blocks[-1].info["cases"] else "if True:")                # a @switch with only a @default
        self.level += 1
        self.emit("pass")
        self.push("case", var=self.blocks[-1].info["var"])

    @directive("endswitch")
    def d_endswitch(self, args: str | None) -> None:
        if self.blocks and self.blocks[-1].kind == "case":
            self.level -= 1
            self.blocks.pop()
        self.pop("switch")

    # ====== loops ==================================================================================================================================
    def loop_header(self, args: str | None, kind: str) -> tuple[str, str, str]:
        """``items as item`` / ``items as key => value`` / ``item in items`` -> (iterable, python for-targets, how to iterate)."""
        if args is None or not args.strip():
            raise self.error(f"@{kind} needs a loop in parentheses")
        text = args.strip()
        pair = re.match(r"^(.*)\s+as\s+(\w+)\s*=>\s*(\w+)\s*$", text, re.S)
        single = re.match(r"^(.*)\s+as\s+(\w+)\s*$", text, re.S)
        python = re.match(r"^(\w+(?:\s*,\s*\w+)*)\s+in\s+(.*)$", text, re.S)
        if pair:
            iterable, targets, how = pair.group(1), f"{pair.group(2)}, {pair.group(3)}", "pairs"
        elif single:
            iterable, targets, how = single.group(1), single.group(2), "items"
        elif python:
            iterable, targets, how = python.group(2), python.group(1), "items"
        else:
            raise self.error(f"@{kind} expects `items as item`, `items as key => value` or `item in items`, not [{text}]")
        return self.expr(iterable, "list"), targets, how

    def open_loop(self, args: str | None, kind: str) -> None:
        iterable, targets, how = self.loop_header(args, kind)
        number = self.uid()
        var, parent = f"__lp{number}", f"__lp{self.loop_stack[-1]}" if self.loop_stack else "None"
        self.emit(f"{var} = __rt.loop({iterable}, {parent}, {how == 'pairs'})")
        self.emit(f"for {targets} in {var}:")
        self.level += 1
        self.emit(f"loop = {var}.loop")
        self.loop_stack.append(number)
        self.push(kind, var=var, parent=parent)

    def leave_loop(self, block: Block) -> None:
        """Back in the enclosing loop's scope: ``loop`` means that loop again."""
        self.loop_stack.pop()
        if block.info["parent"] != "None":
            self.emit(f"loop = {block.info['parent']}.loop")

    def close_loop(self, *kinds: str) -> Block:
        block = self.pop(*kinds)
        self.level -= 1
        self.leave_loop(block)
        return block

    @directive("foreach")
    def d_foreach(self, args: str | None) -> None:
        self.open_loop(args, "foreach")

    @directive("endforeach")
    def d_endforeach(self, args: str | None) -> None:
        self.close_loop("foreach")

    @directive("for")
    def d_for(self, args: str | None) -> None:
        text = self.expr(args, "loop")
        self.open_block(f"for {text}:", "for")
        try:
            ast.parse(f"for {text}:\n    pass")
        except SyntaxError as exc:
            raise self.error(f"@for expects a Python loop header like `i in range(3)`: {exc.msg}") from None

    @directive("endfor")
    def d_endfor(self, args: str | None) -> None:
        self.close_block("for")

    @directive("forelse")
    def d_forelse(self, args: str | None) -> None:
        self.open_loop(args, "forelse")

    @directive("endforelse")
    def d_endforelse(self, args: str | None) -> None:
        block = self.blocks[-1] if self.blocks else None
        if block is not None and block.kind == "forelse" and block.info.get("in_empty"):
            self.level -= 1
            self.blocks.pop()
            return
        self.close_loop("forelse")

    @directive("while")
    def d_while(self, args: str | None) -> None:
        self.open_block(f"while {self.expr(args)}:", "while")

    @directive("endwhile")
    def d_endwhile(self, args: str | None) -> None:
        self.close_block("while")

    def _loop_control(self, word: str, args: str | None) -> None:
        if not any(b.kind in ("foreach", "for", "forelse", "while") for b in self.blocks):
            raise self.error(f"@{word} is only valid inside a loop")
        if args is None or not args.strip():
            self.emit(word)
        else:
            self.emit(f"if {self.expr(args)}:\n    {word}")

    @directive("continue")
    def d_continue(self, args: str | None) -> None:
        self._loop_control("continue", args)

    @directive("break")
    def d_break(self, args: str | None) -> None:
        if self.blocks and self.blocks[-1].kind == "case" and args is None:       # the end of a switch case: nothing to do, cases do not fall through
            return
        self._loop_control("break", args)

    # ====== php and echoes ==========================================================================================================================
    @directive("php")
    def d_php(self, args: str | None) -> None:
        self.emit_python(args or "")                           # (a bare @php is a block, which the scanner has already turned into a token)

    @directive("use")
    def d_use(self, args: str | None) -> None:
        parts = self.pieces(args)
        if not parts or not 1 <= len(parts) <= 2:
            raise self.error("@use takes a dotted path and an optional alias")
        path = ast.literal_eval(parts[0])
        alias = ast.literal_eval(parts[1]) if len(parts) == 2 else None
        module, _, attribute = str(path).rpartition(".")
        self.emit(f"from {module} import {attribute}" + (f" as {alias}" if alias else "") if module else f"import {attribute}" + (f" as {alias}" if alias else ""))

    @directive("inject")
    def d_inject(self, args: str | None) -> None:
        parts = self.pieces(args)
        if len(parts) != 2:
            raise self.error("@inject takes a variable name and a service")
        self.emit(f"{ast.literal_eval(parts[0])} = __rt.inject({parts[1]})")

    @directive("csrf")
    def d_csrf(self, args: str | None) -> None:
        self.output("__rt.helper('csrf_field')()")

    @directive("method")
    def d_method(self, args: str | None) -> None:
        self.output(f"__rt.helper('method_field')({self.expr(args)})")

    @directive("json")
    def d_json(self, args: str | None) -> None:
        self.output(f"__rt.json({self.expr(args)})")

    @directive("class")
    def d_class(self, args: str | None) -> None:
        self.output(f"__rt.class_attribute({self.expr(args)})")

    @directive("style")
    def d_style(self, args: str | None) -> None:
        self.output(f"__rt.style_attribute({self.expr(args)})")

    @directive("checked")
    def d_checked(self, args: str | None) -> None:
        self.output(f"('checked' if ({self.expr(args)}) else '')")

    @directive("selected")
    def d_selected(self, args: str | None) -> None:
        self.output(f"('selected' if ({self.expr(args)}) else '')")

    @directive("disabled")
    def d_disabled(self, args: str | None) -> None:
        self.output(f"('disabled' if ({self.expr(args)}) else '')")

    @directive("readonly")
    def d_readonly(self, args: str | None) -> None:
        self.output(f"('readonly' if ({self.expr(args)}) else '')")

    @directive("required")
    def d_required(self, args: str | None) -> None:
        self.output(f"('required' if ({self.expr(args)}) else '')")

    @directive("lang")
    def d_lang(self, args: str | None) -> None:
        self.output(f"__rt.s(__rt.helper('__')({self.expr(args)}))")

    @directive("vite")
    def d_vite(self, args: str | None) -> None:
        self.output(f"__rt.s(__rt.helper('vite')({self.expr(args)}))")

    @directive("dump")
    def d_dump(self, args: str | None) -> None:
        self.output(f"__rt.dump({self.expr(args)})")

    @directive("dd")
    def d_dd(self, args: str | None) -> None:
        self.emit(f"__rt.dd({self.expr(args)})")

    # ====== layouts, sections, stacks, includes ================================================================================================
    @directive("extends")
    def d_extends(self, args: str | None) -> None:
        if self.extends_seen:
            raise self.error("A template can extend only one layout")
        self.extends_seen = True
        self.emit(f"__rt.extend({self.expr(args)})")

    @directive("section")
    def d_section(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if len(pieces) == 2:                                   # @section('title', 'Home'): the content is the second argument
            self.emit(f"__rt.end_section({pieces[0]}, __rt.s({pieces[1]}), 'stop')")
            return
        if len(pieces) != 1:
            raise self.error("@section takes a name, and optionally the content as a second argument")
        var = f"__sec{self.uid()}"
        self.emit(f"def {var}():")
        self.level += 1
        self.emit("__out = []")
        self.push("section", var=var, name=pieces[0])

    def _end_section(self, mode: str) -> None:
        block = self.pop("section")
        self.emit("return ''.join(__out)")
        self.level -= 1
        self.emit(f"__rt.end_section({block.info['name']}, {block.info['var']}(), {mode!r})")
        if mode == "show":
            self.output(f"__rt.yield_content({block.info['name']})")

    @directive("endsection")
    def d_endsection(self, args: str | None) -> None:
        self._end_section("stop")

    @directive("stop")
    def d_stop(self, args: str | None) -> None:
        self._end_section("stop")

    @directive("show")
    def d_show(self, args: str | None) -> None:
        self._end_section("show")

    @directive("append")
    def d_append(self, args: str | None) -> None:
        self._end_section("append")

    @directive("overwrite")
    def d_overwrite(self, args: str | None) -> None:
        self._end_section("overwrite")

    @directive("parent")
    def d_parent(self, args: str | None) -> None:
        if not any(b.kind == "section" for b in self.blocks):
            raise self.error("@parent is only valid inside a @section")
        self.output("__rt.PARENT")

    @directive("yield")
    def d_yield(self, args: str | None) -> None:
        self.output(f"__rt.yield_content({self.expr(args)})")

    def _stack_block(self, kind: str, args: str | None, condition: str | None = None) -> None:
        pieces = self.pieces(args)
        var = f"__st{self.uid()}"
        self.emit(f"def {var}():")
        self.level += 1
        self.emit("__out = []")
        self.push(kind, var=var, name=pieces[0] if pieces else "''", extra=pieces[1:], condition=condition)

    @directive("push")
    def d_push(self, args: str | None) -> None:
        self._stack_block("push", args)

    @directive("prepend")
    def d_prepend(self, args: str | None) -> None:
        self._stack_block("prepend", args)

    @directive("pushOnce")
    def d_push_once(self, args: str | None) -> None:
        self._stack_block("push_once", args)

    @directive("prependOnce")
    def d_prepend_once(self, args: str | None) -> None:
        self._stack_block("prepend_once", args)

    @directive("pushIf")
    def d_push_if(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if len(pieces) < 2:
            raise self.error("@pushIf takes a condition and a stack name")
        var = f"__st{self.uid()}"
        self.emit(f"def {var}():")
        self.level += 1
        self.emit("__out = []")
        self.push("push_if", var=var, name=pieces[1], extra=[], condition=pieces[0])

    def _end_stack(self, *kinds: str) -> None:
        block = self.pop(*kinds)
        self.emit("return ''.join(__out)")
        self.level -= 1
        name, var = block.info["name"], block.info["var"]
        method = "prepend" if block.kind.startswith("prepend") else "push"
        if block.kind in ("push_once", "prepend_once"):
            ident = block.info["extra"][0] if block.info["extra"] else repr(f"{self.name}:{block.line}")
            self.emit(f"if __rt.once({ident}):\n    __rt.{method}({name}, {var}())")
        elif block.kind == "push_if":
            self.emit(f"if {block.info['condition']}:\n    __rt.push({name}, {var}())")
        else:
            self.emit(f"__rt.{method}({name}, {var}())")

    @directive("endpush")
    def d_endpush(self, args: str | None) -> None:
        self._end_stack("push")

    @directive("endprepend")
    def d_endprepend(self, args: str | None) -> None:
        self._end_stack("prepend")

    @directive("endPushOnce")
    def d_end_push_once(self, args: str | None) -> None:
        self._end_stack("push_once")

    @directive("endPrependOnce")
    def d_end_prepend_once(self, args: str | None) -> None:
        self._end_stack("prepend_once")

    @directive("endPushIf")
    def d_end_push_if(self, args: str | None) -> None:
        self._end_stack("push_if")

    @directive("stack")
    def d_stack(self, args: str | None) -> None:
        self.output(f"__rt.stack({self.expr(args)})")

    @directive("once")
    def d_once(self, args: str | None) -> None:
        self.open_block(f"if __rt.once({self.name!r} + ':{self.token.line}:{self.uid()}'):", "once")

    @directive("endonce")
    def d_endonce(self, args: str | None) -> None:
        self.close_block("once")

    @directive("include")
    def d_include(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not 1 <= len(pieces) <= 2:
            raise self.error("@include takes a view name and optional data")
        self.output(f"__rt.include({pieces[0]}, {pieces[1] if len(pieces) == 2 else '{}'}, locals())")

    @directive("includeIf")
    def d_include_if(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not 1 <= len(pieces) <= 2:
            raise self.error("@includeIf takes a view name and optional data")
        self.output(f"(__rt.include({pieces[0]}, {pieces[1] if len(pieces) == 2 else '{}'}, locals()) if __rt.view_exists({pieces[0]}) else '')")

    @directive("includeWhen")
    def d_include_when(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not 2 <= len(pieces) <= 3:
            raise self.error("@includeWhen takes a condition, a view name and optional data")
        self.output(f"(__rt.include({pieces[1]}, {pieces[2] if len(pieces) == 3 else '{}'}, locals()) if {pieces[0]} else '')")

    @directive("includeUnless")
    def d_include_unless(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not 2 <= len(pieces) <= 3:
            raise self.error("@includeUnless takes a condition, a view name and optional data")
        self.output(f"(__rt.include({pieces[1]}, {pieces[2] if len(pieces) == 3 else '{}'}, locals()) if not ({pieces[0]}) else '')")

    @directive("includeFirst")
    def d_include_first(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not 1 <= len(pieces) <= 2:
            raise self.error("@includeFirst takes a list of view names and optional data")
        self.output(f"__rt.include_first({pieces[0]}, {pieces[1] if len(pieces) == 2 else '{}'}, locals())")

    @directive("each")
    def d_each(self, args: str | None) -> None:
        pieces = self.pieces(args)
        if not 3 <= len(pieces) <= 4:
            raise self.error("@each takes a view, a list, the variable name and optionally an empty view")
        self.output(f"__rt.each({', '.join(pieces)}, _scope=locals())")

    @directive("props")
    def d_props(self, args: str | None) -> None:
        self.props_list(args, self.props, "props")

    @directive("aware")
    def d_aware(self, args: str | None) -> None:
        self.props_list(args, self.aware, "aware")

    def props_list(self, args: str | None, into: list[tuple[str, str | None]], runtime: str) -> None:
        text = self.expr(args)
        try:
            node = ast.parse(text, mode="eval").body
        except SyntaxError:                                    # pragma: no cover - expr() has just parsed it
            raise
        if not isinstance(node, (ast.List, ast.Tuple, ast.Dict)):
            raise self.error(f"@{runtime} takes a list of names or a dict of names and defaults")
        if isinstance(node, ast.Dict):
            entries = [(k.value if isinstance(k, ast.Constant) and isinstance(k.value, str) else self._bad(runtime), ast.get_source_segment(text, v)) for k, v in zip(node.keys, node.values)]
        else:
            entries = [(ast.literal_eval(e) if isinstance(e, ast.Constant) and isinstance(e.value, str) else self._bad(runtime), None) for e in node.elts]
        into.extend(entries)
        self.emit(f"__rt.{runtime}({text})")
        if runtime == "props":
            self.emit("attributes = __rt.data['attributes']")
        for name, _ in entries:
            self.emit(f"{name} = __rt.prop({name!r})" if runtime == "props" else f"{name} = __rt.aware_value({name!r})")

    def _bad(self, runtime: str) -> Any:
        raise self.error(f"@{runtime} names must be string literals")
