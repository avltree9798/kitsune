"""Generators and core commands, run in-process against a freshly created project."""
import io
import py_compile
import sys

import pytest

from kitsune.console.command import Output
from kitsune.console.installer import create_project
from kitsune.foundation import Application


@pytest.fixture
def project(tmp_path):
    path = create_project("gen", tmp_path)
    app = Application.configure(path).with_config({"session.driver": "array", "app.env": "testing"}).create()
    return app, path


async def shok(app, *argv):
    out = Output(io.StringIO(), colour=False)
    code = await app.make("console").run(list(argv), out)
    return code, out.stream.getvalue()


async def test_every_generator_writes_compilable_code(project):
    app, path = project
    cases = {
        ("make:model", "Invoice"): "app/models/invoice.py", ("make:controller", "Report"): "app/http/controllers/report_controller.py",
        ("make:request", "StoreThing"): "app/http/requests/store_thing_request.py", ("make:middleware", "Audit"): "app/http/middleware/audit.py",
        ("make:provider", "Billing"): "app/providers/billing_service_provider.py", ("make:seeder", "Invoice"): "database/seeders/invoice_seeder.py",
        ("make:factory", "Invoice"): "database/factories/invoice_factory.py", ("make:command", "SendReport"): "app/console/commands/send_report_command.py",
        ("make:policy", "Invoice"): "app/policies/invoice_policy.py", ("make:resource", "Invoice"): "app/http/resources/invoice_resource.py",
        ("make:event", "InvoicePaid"): "app/events/invoice_paid.py", ("make:listener", "SendReceipt"): "app/listeners/send_receipt.py",
        ("make:test", "Invoice"): "tests/test_invoice.py",
    }
    for (cmd, name), rel in cases.items():
        code, text = await shok(app, cmd, name)
        assert code == 0 and (path / rel).exists(), (cmd, name, text, rel)
        py_compile.compile(str(path / rel), doraise=True)
        assert (await shok(app, cmd, name))[0] == 1                                         # never overwrites silently
        assert (await shok(app, cmd, name, "--force"))[0] == 0
        assert (await shok(app, cmd, "../../escape"))[0] == 1
    assert not (path.parent / "escape.py").exists()


async def test_controller_variants_and_model_extras(project):
    app, path = project
    for opts, name in ((["--resource"], "Res"), (["--api"], "Api"), (["--invokable"], "Inv"), (["--model=Post"], "Bound"), ([], "Plain")):
        assert (await shok(app, "make:controller", name, *opts))[0] == 0
        py_compile.compile(str(path / f"app/http/controllers/{name.lower()}_controller.py"), doraise=True)
    assert "async def show" in (path / "app/http/controllers/res_controller.py").read_text()
    assert "Post" in (path / "app/http/controllers/bound_controller.py").read_text()
    code, text = await shok(app, "make:model", "Gadget", "--all")
    assert code == 0
    for rel in ("app/models/gadget.py", "database/factories/gadget_factory.py", "database/seeders/gadget_seeder.py", "app/http/controllers/gadget_controller.py"):
        assert (path / rel).exists(), rel
    assert any(p.name.endswith("create_gadgets_table.py") for p in (path / "database/migrations").glob("*.py"))
    assert (await shok(app, "make:model", "Widget", "-m", "-f", "-s", "-c", "-r"))[0] == 0
    assert (await shok(app, "make:model", "Sub/Thing"))[0] == 0 and (path / "app/models/sub/thing.py").exists()
    assert (await shok(app, "make:model", "bad name"))[0] == 1
    assert (await shok(app, "make:factory", "Thing", "--model=Gadget"))[0] == 0


async def test_make_migration_variants(project):
    app, path = project
    migrations = path / "database/migrations"
    for argv in (("create_orders_table",), ("add_total_to_orders_table",), ("rename_things", "--table=orders"), ("make_things", "--create=things")):
        assert (await shok(app, "make:migration", *argv))[0] == 0, argv
    assert (await shok(app, "make:migration", "create_orders_table"))[0] == 1
    assert (await shok(app, "make:migration", "bad;name"))[0] == 1
    assert (await shok(app, "make:migration", "okname", "--table=bad;table"))[0] == 1
    assert (await shok(app, "make:migration", "x", "--model=Nope"))[0] == 1
    assert (await shok(app, "make:migration", "create_users_again_table", "--model=app.models.user.User"))[0] == 0
    assert "add_total_to_orders_table" in " ".join(p.name for p in migrations.glob("*.py"))
    assert (await shok(app, "migrate:diff", "d"))[0] == 1 and (await shok(app, "migrate:diff", "d;d", "--model=User"))[0] == 1


async def test_core_commands(project, monkeypatch):
    app, path = project
    code, text = await shok(app, "list")
    assert code == 0 and "make:model" in text and "migrate" in text
    assert "Shokunin" in text
    code, text = await shok(app, "about")
    assert code == 0 and "Pyloquent" in text and "Environment" in text
    code, text = await shok(app, "inspire")
    assert code == 0 and text.strip()
    code, text = await shok(app, "key:generate", "--show")
    assert code == 0 and "base64:" in text
    (path / ".env").write_text("APP_KEY=\nAPP_NAME=x\n")
    assert (await shok(app, "key:generate"))[0] == 0 and "APP_KEY=base64:" in (path / ".env").read_text()
    assert (await shok(app, "key:generate"))[0] == 1                                       # already set
    assert (await shok(app, "key:generate", "--force"))[0] == 0
    (path / ".env").write_text("OTHER=1\n")
    assert (await shok(app, "key:generate"))[0] == 0 and (path / ".env").read_text().startswith("APP_KEY=base64:")
    (path / ".env").unlink()
    assert (await shok(app, "key:generate"))[0] == 0 and (path / ".env").exists()
    (path / ".env").unlink()
    (path / ".env.example").unlink()
    assert (await shok(app, "key:generate"))[0] == 0

    code, text = await shok(app, "route:list")
    assert code == 0 and "Showing [" in text
    from kitsune.facades import Route

    class Ctl:
        def go(self):
            return "x"

    Route.get("/ctl", [Ctl, "go"]).name("ctl.go")
    Route.get("/inst", [Ctl(), "go"])
    Route.post("/fn", lambda: "x")
    code, text = await shok(app, "route:list", "--method=post")
    assert "/fn" in text and "Ctl@go" not in text
    code, text = await shok(app, "route:list", "--name=ctl", "--path=ctl", "--method=get")
    assert "Ctl@go" in text and "/fn" not in text
    code, text = await shok(app, "route:list")
    assert "Ctl@go" in text and "<lambda>" in text
    assert "/inst" not in (await shok(app, "route:list", "--name=ctl"))[1] and "/fn" not in (await shok(app, "route:list", "--path=ctl"))[1]
    code, text = await shok(app, "config:show", "app.name")
    assert code == 0 and text.strip() == '"Gen"'


async def test_maintenance_mode_commands(project):
    app, path = project
    flag = path / "storage/framework/down"
    assert (await shok(app, "up"))[1].strip().endswith("already up.")
    code, text = await shok(app, "down", "--secret=open-sesame", "--retry=60", "--except=/health", "--status=503")
    assert code == 0 and flag.exists() and "/open-sesame" in text
    import json

    assert json.loads(flag.read_text()) == {"secret": "open-sesame", "retry": "60", "status": 503, "except": ["/health"]}
    assert (await shok(app, "up"))[0] == 0 and not flag.exists()
    assert (await shok(app, "down", "--secret=no spaces!"))[0] == 1
    assert (await shok(app, "down"))[0] == 0 and json.loads(flag.read_text()) == {"status": 503}


def test_serve_test_and_tinker_run_outside_the_event_loop(tmp_path, monkeypatch, capsys):
    path = create_project("gen2", tmp_path)
    monkeypatch.chdir(path)
    app = Application.configure(path).with_config({"session.driver": "array", "app.env": "testing"}).create()
    kernel = app.make("console")
    served = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: served.update(args=a, kwargs=k))
    assert kernel.main(["serve", "--port=9001", "--reload"]) == 0
    assert served["kwargs"]["port"] == 9001 and served["kwargs"]["reload"] is True and "9001" in capsys.readouterr().out
    assert kernel.main(["serve", "--bogus"]) == 1
    import subprocess

    calls = []
    monkeypatch.setattr(subprocess, "call", lambda cmd, **kw: calls.append((cmd, kw)) or 3)
    assert kernel.main(["test", "--", "-k", "thing"]) == 3
    assert calls[0][0][-2:] == ["-k", "thing"] and calls[0][1]["env"]["APP_ENV"] == "testing"
    import code as codemod

    seen = {}
    monkeypatch.setattr(codemod, "interact", lambda **kw: seen.update(kw))
    assert kernel.main(["tinker"]) == 0
    assert "app" in seen["local"] and "Route" in seen["local"] and "run" in seen["local"]
