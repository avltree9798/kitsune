"""The shokunin signature DSL, argument/option parsing and command execution."""
import io

import pytest

from kitsune.console.command import Command, InputError, Output, parse_signature


def test_signature_parsing_covers_arguments_and_options():
    d = parse_signature("send:mail {user : The id} {tags?*} {--q|queue= : Queue name} {--F|force} {--times=3} {--only=*}")
    assert d.name == "send:mail"
    assert [(a.name, a.required, a.array) for a in d.arguments] == [("user", True, False), ("tags", False, True)]
    assert d.arguments[0].description == "The id"
    opts = {o.name: o for o in d.options}
    assert opts["queue"].shortcut == "q" and opts["queue"].accepts_value and opts["force"].shortcut == "F" and not opts["force"].accepts_value
    assert opts["times"].default == "3" and opts["only"].array


class Greet(Command):
    signature = "greet {name} {greeting=Hello} {--yell} {--t|times=1} {--tag=*}"
    description = "Greets"

    async def handle(self):
        text = f"{self.argument('greeting')} {self.argument('name')}"
        self.line(text.upper() if self.option("yell") else text)
        return int(self.option("times")) - 1


def parsed(argv):
    cmd = Greet()
    cmd.parse(argv)
    return cmd


def test_argv_parsing_arguments_defaults_flags_values_and_arrays():
    c = parsed(["Ann"])
    assert c.arguments() == {"name": "Ann", "greeting": "Hello"} and c.option("yell") is False and c.option("times") == "1"
    c = parsed(["Ann", "Hi", "--yell", "-t", "3", "--tag=a", "--tag", "b"])
    assert c.argument("greeting") == "Hi" and c.option("yell") is True and c.option("times") == "3" and c.option("tag") == ["a", "b"]
    assert parsed(["-t5", "Bo"]).option("times") == "5" and parsed(["--times=7", "Bo"]).option("times") == "7"
    assert parsed(["--", "-weird-name"]).argument("name") == "-weird-name"


@pytest.mark.parametrize("argv,message", [
    ([], "missing"), (["a", "b", "c"], "Too many"), (["a", "--nope"], "does not exist"), (["a", "-x"], "does not exist"),
    (["a", "--yell=1"], "does not accept a value"), (["a", "--times"], "requires a value"),
])
def test_bad_input_raises_input_error(argv, message):
    with pytest.raises(InputError, match=message):
        parsed(argv)


async def test_kernel_runs_registered_commands_and_reports_unknown_ones(app):
    kernel = app.make("console")
    kernel.register(Greet)
    out = Output(io.StringIO(), colour=False)
    assert await kernel.run(["greet", "Ann", "--yell"], out) == 0
    assert "HELLO ANN" in out.stream.getvalue()
    assert await kernel.run(["greet", "Ann", "-t", "3"], Output(io.StringIO(), colour=False)) == 2          # exit code from handle()
    bad = Output(io.StringIO(), colour=False)
    assert await kernel.run(["gret"], bad) == 1 and "greet" in bad.stream.getvalue()                      # did-you-mean
    assert await kernel.run(["greet"], Output(io.StringIO(), colour=False)) == 1
    helped = Output(io.StringIO(), colour=False)
    assert await kernel.run(["greet", "--help"], helped) == 0 and "--yell" in helped.stream.getvalue()


async def test_closure_commands_and_programmatic_calls(app):
    kernel = app.make("console")

    @kernel.command("add {a} {b}", description="adds")
    def add(command, a, b):
        command.line(str(int(a) + int(b)))

    out = Output(io.StringIO(), colour=False)
    assert await kernel.run(["add", "2", "3"], out) == 0 and out.stream.getvalue().strip() == "5"
    assert kernel.find("add").description == "adds"
    assert await kernel.call("add", {"a": "1", "b": "1"}) == 0


async def test_form_request_authorise_returns_403(app, client):
    from kitsune.facades import Route
    from kitsune.validation import FormRequest

    class Locked(FormRequest):
        def authorise(self):
            return False

        def rules(self):
            return {"x": "required"}

    async def handler(form: Locked):
        return form.validated()

    Route.post("/locked", handler)
    (await client.post_json("/locked", {"x": 1})).assert_forbidden()
