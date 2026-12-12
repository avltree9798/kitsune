"""The console kernel, command DSL, prompts, the project-finding CLI and the installer."""
import io
import os
import sys
from pathlib import Path

import pytest

from kitsune.console import cli, installer
from kitsune.console.command import Command, InputError, Output, parse_signature
from kitsune.console.installer import create_project
from kitsune.foundation import Application


@pytest.fixture
def project(tmp_path):
    path = create_project("kern", tmp_path)
    app = Application.configure(path).with_config({"session.driver": "array", "app.env": "testing"}).create()
    return app, path


async def shok(app, *argv, colour=False):
    out = Output(io.StringIO(), colour=colour)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


def test_signature_parsing_covers_every_token_form():
    d = parse_signature("demo:run {name} {opt?} {def=x} {many*} {--f|flag} {--v|value=} {--d=dflt} {--list=*} {--empty=} {bare : Described}")
    args = {a.name: a for a in d.arguments}
    assert d.name == "demo:run" and args["name"].required and not args["opt"].required and args["def"].default == "x" and not args["def"].required
    assert args["many"].array and args["many"].default == [] and args["bare"].description == "Described"
    opts = {o.name: o for o in d.options}
    assert opts["flag"].shortcut == "f" and not opts["flag"].accepts_value and opts["flag"].default is False
    assert opts["value"].accepts_value and opts["value"].default is None and opts["d"].default == "dflt" and opts["list"].array and opts["list"].default == []
    assert opts["empty"].default is None


def test_parsing_arguments_and_options():
    class C(Command):
        signature = "c {a} {b?} {rest*} {--s|silent} {--n|name=} {--tag=*} {--level=1}"

    c = C()
    c.parse(["x", "--name=Ann", "-s", "--tag", "t1", "--tag=t2", "--level", "3", "y", "z"])
    assert c.arguments() == {"a": "x", "b": "y", "rest": ["z"]} and c.options()["name"] == "Ann" and c.option("silent") is True and c.option("tag") == ["t1", "t2"] and c.option("level") == "3"
    c.parse(["x", "-nBob", "-n=Cy"])
    assert c.option("name") == "Cy"
    c.parse(["x", "-sn", "Dee"])
    assert c.option("silent") is True and c.option("name") == "Dee"
    c.parse(["--", "-x", "-y"])
    assert c.argument("a") == "-x" and c.argument("b") == "-y"
    c.parse(["-5", "6"])
    assert c.argument("a") == "-5" and c.argument("b") == "6"
    for bad, message in ((["x", "--nope"], 'The "--nope" option does not exist.'), (["x", "--silent=1"], "does not accept a value"), (["x", "--name"], 'requires a value'),
                         (["x", "-q"], 'The "-q" option does not exist.'), (["x", "-n"], 'The "-n" option requires a value.'), ([], 'missing: "a"'),
                         (["x", "-sn"], "requires a value")):
        with pytest.raises(InputError, match=message):
            c.parse(bad)

    class Two(Command):
        signature = "two {a}"

    with pytest.raises(InputError, match="Too many arguments"):
        Two().parse(["1", "2"])


def test_set_input_and_output_helpers(capsys, monkeypatch):
    class C(Command):
        signature = "c {a?} {--force} {--tag=*}"

    c = C()
    c.set_input({"a": "v"}, {"--force": True, "tag": ["x"]})
    assert c.argument("a") == "v" and c.option("force") is True and c.option("tag") == ["x"]
    c.set_input()
    assert c.argument("a") is None and c.option("force") is False and c.option("tag") == []
    c.out = Output(io.StringIO(), colour=False)
    c.line("l")
    c.info("i")
    c.comment("c")
    c.warn("w")
    c.error("e")
    c.newline(2)
    c.table(["A", "B"], [["1", 22], ["333", "4"]])
    c.table(["Only"], [])
    text = c.out.stream.getvalue()
    assert "l\ni\nc\nw\nERROR  e\n\n\n" in text and "| 333 | 4  |" in text and "| Only |" in text
    coloured = Command()
    coloured.out = Output(io.StringIO(), colour=True)
    coloured.error("bad")
    assert "\033[" in coloured.out.stream.getvalue()
    monkeypatch.setattr("builtins.input", lambda prompt="": answers.pop(0))
    answers = ["Zed", "", "YES", "n", "", "", "1", "", "other", "9"]
    assert c.ask("Name?") == "Zed" and c.ask("Name?", "dflt") == "dflt"
    assert c.confirm("Sure?") is True and c.confirm("Sure?") is False and c.confirm("Sure?", True) is True and c.confirm("Sure?") is False
    assert c.choice("Pick", ["a", "b"]) == "b" and c.choice("Pick", ["a", "b"], "a") == "a" and c.choice("Pick", ["a", "b"]) == "other" and c.choice("Pick", ["a", "b"]) == "9"
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "s3cret")
    assert c.secret("Password") == "s3cret"
    assert Output().stream is sys.stdout and Output(io.StringIO()).colour is False
    monkeypatch.setenv("NO_COLOR", "1")

    class Tty(io.StringIO):
        def isatty(self):
            return True

    assert Output(Tty()).colour is False
    monkeypatch.delenv("NO_COLOR")
    assert Output(Tty()).colour is True


async def test_kernel_registration_closures_and_call(project, tmp_path):
    app, path = project
    kernel = app.make("console")

    @kernel.command("greet {name} {--shout} {--times=1}")
    async def greet(command, name, shout, times):
        """Say hello."""
        command.line(("HELLO " if shout else "hello ") + name + f" x{times}")
        return 3

    kernel.command("quiet {--x}", lambda x: None, "Does nothing").purpose("Really nothing")
    assert kernel.find("greet").description == "Say hello." and kernel.find("quiet").description == "Really nothing"
    code, text = await shok(app, "greet", "Ann", "--shout", "--times=2")
    assert code == 3 and "HELLO Ann x2" in text
    assert (await shok(app, "quiet"))[0] == 0
    out = Output(io.StringIO(), colour=False)
    assert await kernel.call("greet", {"name": "Bo"}, {"times": 5}, out) == 3 and "hello Bo x5" in out.stream.getvalue()
    assert await kernel.call("quiet") == 0
    with pytest.raises(KeyError, match="not defined"):
        await kernel.call("nope")
    code, text = await shok(app, "migrat")
    assert code == 1 and 'Command "migrat" is not defined' in text and "Did you mean" in text and "migrate" in text
    code, text = await shok(app, "zzzzzzzzzz")
    assert code == 1 and "Did you mean" not in text
    code, text = await shok(app, "greet")
    assert code == 1 and 'missing: "name"' in text
    code, text = await shok(app, "greet", "--help")
    assert code == 0 and "Usage:" in text and "<name>" in text and "--shout" in text and "Arguments:" in text and "Options:" in text
    code, text = await shok(app, "up", "-h")
    assert code == 0 and "Usage:" in text and "Arguments:" not in text
    code, text = await shok(app, "make:model", "--help")
    assert "-m, --migration" in text and "--force" in text
    assert (await shok(app, "list", colour=True))[1].count("\033[") > 5
    assert (await shok(app))[0] == 0                                                          # no arguments: the list


async def test_kernel_discovers_app_commands_route_file_and_extra_commands(project):
    app, path = project
    commands = path / "app/console/commands"
    commands.mkdir(parents=True, exist_ok=True)
    (commands / "__init__.py").write_text("")
    (commands / "ping_command.py").write_text("from kitsune.console.command import Command\n\nclass Ping(Command):\n    signature = 'app:ping'\n    description = 'Pong'\n\n"
                                              "    async def handle(self):\n        self.info('pong')\n        return 0\n")
    (commands / "_private.py").write_text("raise RuntimeError('must never be imported')\n")
    (commands / "helpers.py").write_text("from kitsune.console.command import Command\n\nclass Unsigned(Command):\n    pass\n")
    (commands / "notes.txt").write_text("not python")
    fresh = Application.configure(path).with_routing(commands="routes/console.py").with_config({"session.driver": "array"}).create()
    code, text = await shok(fresh, "app:ping")
    assert code == 0 and "pong" in text
    assert fresh.make("console").find("proverb") is not None                                  # routes/console.py closures are loaded
    assert (await shok(fresh, "proverb"))[0] == 0
    assert "Unsigned" not in " ".join(c.name for c in fresh.make("console").all().values())


async def test_kernel_starts_and_stops_services_around_a_command(project):
    app, _ = project
    events = []

    class Probe(Command):
        signature = "probe {--lazy}"
        boots_services = True

        async def handle(self):
            events.append(("handle", app._started))
            return None

    app.make("console").register(Probe)
    assert not app._started
    assert (await shok(app, "probe"))[0] == 0
    assert events == [("handle", True)] and not app._started                                   # started and stopped by the command
    await app.ensure_started()
    events.clear()
    assert (await shok(app, "probe"))[0] == 0 and app._started                                  # already running: left alone
    await app.shutdown()


# ---- the shokunin entry point ------------------------------------------------------------------------------------------------
def test_find_project_walks_up_and_load_app_runs_the_bootstrap(tmp_path, monkeypatch, capsys):
    assert cli.find_project(tmp_path) is None
    path = create_project("clitest", tmp_path)
    nested = path / "app" / "deep"
    nested.mkdir(parents=True)
    assert cli.find_project(nested) == path.resolve() and cli.find_project(path) == path.resolve()
    monkeypatch.chdir(tmp_path)
    assert cli.main(["list"]) == 1 and "no application found" in capsys.readouterr().err
    monkeypatch.chdir(nested)
    saved_path, saved_modules = list(sys.path), dict(sys.modules)
    try:
        assert cli.main(["inspire"]) == 0
        assert Path.cwd() == path.resolve() and str(path.resolve()) in sys.path[0]
    finally:
        sys.path[:] = saved_path
        for name in set(sys.modules) - set(saved_modules):
            del sys.modules[name]
        os.chdir(tmp_path)
    assert capsys.readouterr().out.strip()


# ---- the kitsune installer --------------------------------------------------------------------------------------------------
def test_installer_main(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert installer.main(["--version"]) == 0 and "Kitsune installer" in capsys.readouterr().out
    assert installer.main(["-V"]) == 0
    assert installer.main([]) == 1 and "Usage: kitsune new <name>" in capsys.readouterr().err
    assert installer.main(["make", "x"]) == 1 and installer.main(["new"]) == 1 and installer.main(["new", "a", "b"]) == 1
    assert installer.main(["new", "../evil"]) == 1 and "Invalid project name" in capsys.readouterr().err
    assert installer.main(["new", "1bad"]) == 1
    assert installer.main(["new", "shop"]) == 0
    out = capsys.readouterr().out
    assert "Application [shop] created" in out and (tmp_path / "shop" / ".env").exists()
    assert installer.main(["new", "shop"]) == 1 and "not empty" in capsys.readouterr().err
    env = (tmp_path / "shop" / ".env").read_text()
    assert "APP_KEY=base64:" in env and "APP_NAME=Shop" in env and os.access(tmp_path / "shop" / "shokunin", os.X_OK)
    sys.argv, saved = ["kitsune", "new", "from-argv"], sys.argv
    try:
        assert installer.main() == 0 and (tmp_path / "from-argv").is_dir()
    finally:
        sys.argv = saved


def test_installer_copies_binary_files_untouched(tmp_path):
    from kitsune.console.installer import _copy_tree

    class Entry:
        def __init__(self, name, data=None, children=None):
            self.name, self._data, self._children = name, data, children

        def is_dir(self):
            return self._children is not None

        def iterdir(self):
            return self._children

        def read_bytes(self):
            return self._data

    source = Entry("root", children=[Entry("logo.png", b"\x89PNG\xff\xfe__APP_NAME__"), Entry("a.py", b"x = '__APP_NAME__'"), Entry("skip.pyc", b"x"),
                                     Entry("__pycache__", children=[Entry("n.py", b"x")]), Entry(".gitignore", b"__APP_NAME__"), Entry("sub", children=[Entry("b.md", b"__APP_NAME__")])])
    assert _copy_tree(source, tmp_path / "out", {"__APP_NAME__": "Shop"}) == 4
    assert (tmp_path / "out" / "logo.png").read_bytes() == b"\x89PNG\xff\xfe__APP_NAME__"
    assert (tmp_path / "out" / "a.py").read_text() == "x = 'Shop'" and (tmp_path / "out" / ".gitignore").read_text() == "Shop" and (tmp_path / "out/sub/b.md").read_text() == "Shop"
    assert not (tmp_path / "out" / "skip.pyc").exists() and not (tmp_path / "out" / "__pycache__").exists()


async def test_builder_registered_commands_and_closure_arguments_it_does_not_know(project):
    app, path = project

    class Hello(Command):
        signature = "builder:hello"

        async def handle(self):
            self.info("hi from the builder")

    built = Application.configure(path).with_commands([Hello]).with_config({"session.driver": "array"}).create()
    code, text = await shok(built, "builder:hello")
    assert code == 0 and "hi from the builder" in text
    kernel = app.make("console")
    kernel.command("odd {--x}", lambda x, unknown=7: x)
    assert (await shok(app, "odd"))[0] == 0                                                   # parameters the command doesn't know are left to their defaults


async def test_a_command_calls_another_command(project):
    app, _ = project
    seen = []

    class Outer(Command):
        signature = "outer"

        async def handle(self):
            seen.append(await self.call("inner", {"word": "x"}, {"loud": True}))
            return 0

    class Inner(Command):
        signature = "inner {word} {--loud}"

        async def handle(self):
            self.info(self.argument("word").upper() if self.option("loud") else self.argument("word"))
            return 4

    kernel = app.make("console")
    kernel.register(Outer)
    kernel.register(Inner)
    code, text = await shok(app, "outer")
    assert code == 0 and seen == [4] and "X" in text
