"""Pint: style fixing with Ruff and a preset."""
import io
import json
import subprocess

import pytest

from kitsune.console.command import Output
from kitsune.console.commands.tooling import PRESETS, ruff_config
from kitsune.foundation import Application

UGLY = "import sys,os\nx = {  'a':1,\n   'b' :2}\ndef f( a ):\n    return a+1\n"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "app").mkdir(parents=True)
    (root / "app" / "ugly.py").write_text(UGLY)
    (root / "app" / "clean.py").write_text("X = 1\n")
    app = Application.configure(root).with_config({"session.driver": "array"}).create()

    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        return await app.make("console").run(list(argv), out), out.stream.getvalue()

    run.root = root
    return run


async def test_test_mode_reports_without_changing(project):
    code, out = await project("pint", "--test")
    assert code == 1 and (project.root / "app" / "ugly.py").read_text() == UGLY
    code, out = await project("pint", "--test", "app/clean.py")
    assert code == 0 and "clean" in out


async def test_pint_repairs_style(project):
    code, out = await project("pint")
    fixed = (project.root / "app" / "ugly.py").read_text()
    assert code == 0 and "import os" not in fixed and "import sys" not in fixed and '"a": 1' in fixed.replace("'", '"') and "def f(a):" in fixed and "a + 1" in fixed
    assert (await project("pint", "--test"))[0] == 0


async def test_dirty_files_only(project):
    root = project.root
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", "x"], cwd=root, check=True)
    (root / "app" / "clean.py").write_text("y   =   2\n")
    code, out = await project("pint", "--dirty")
    assert (root / "app" / "clean.py").read_text() == "y = 2\n" and (root / "app" / "ugly.py").read_text() == UGLY           # only the changed file was touched
    (root / "app" / "clean.py").write_text("y = 2\n")
    subprocess.run(["git", "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-qam", "y"], cwd=root, check=True)
    code, out = await project("pint", "--dirty")
    assert code == 0 and "Nothing to check" in out
    (root / "app" / "notes.txt").write_text("not python\n")                                               # changed, but not Python
    (root / "app" / "renamed.py").write_text("z   = 3\n")
    subprocess.run(["git", "mv", "app/clean.py", "app/moved.py"], cwd=root, check=True)
    code, out = await project("pint", "--dirty")
    assert (root / "app" / "renamed.py").read_text() == "z = 3\n" and (root / "app" / "moved.py").is_file()


async def test_configuration_and_errors(project):
    root = project.root
    (root / "pint.json").write_text(json.dumps({"preset": "strict", "exclude": ["app/ugly.py"], "quote_style": "single", "line_length": 100}))
    code, out = await project("pint", "--test")
    assert code == 0                                                                                      # the ugly file is excluded
    (root / "app" / "quotes.py").write_text('NAME = "x"\n')
    await project("pint")
    assert (root / "app" / "quotes.py").read_text() == "NAME = 'x'\n"
    assert (await project("pint", "--preset=nope"))[0] == 1
    (root / "bad.json").write_text("{")
    assert (await project("pint", "--config=bad.json"))[0] == 1
    (root / "mini.json").write_text(json.dumps({"preset": "minimal", "rules": {"select": ["F401"], "ignore": []}}))
    assert (await project("pint", "--config=mini.json", "--test", "app/clean.py"))[0] == 0
    assert set(PRESETS) == {"kitsune", "strict", "minimal"} and 'quote-style = "double"' in ruff_config({"preset": "kitsune"})


async def test_a_missing_ruff_is_explained(project, monkeypatch):
    real = subprocess.run

    def fake(command, *args, **kwargs):
        if command[1:4] == ["-m", "ruff", "--version"]:
            return subprocess.CompletedProcess(command, 1, b"", b"")
        return real(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake)
    code, out = await project("pint")
    assert code == 1 and "pip install" in out
