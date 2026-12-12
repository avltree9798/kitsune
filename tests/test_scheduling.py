"""Cron expressions, the fluent frequency API, constraints, locks, and schedule:run/list/work."""
import asyncio
import datetime as dt
import io

import pytest

from kitsune.console.command import Command, Output
from kitsune.facades import Process, Schedule
from kitsune.queue import Job
from kitsune.scheduling import CronError, CronExpression
from kitsune.support.process import ProcessFailed, ProcessResult, ProcessTimedOut

D = dt.datetime
CALLS: list = []


@pytest.fixture(autouse=True)
def reset():
    CALLS.clear()


# ---- cron --------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("expr,when,expected", [
    ("* * * * *", D(2024, 5, 6, 3, 4), True),
    ("30 9 * * *", D(2024, 5, 6, 9, 30), True), ("30 9 * * *", D(2024, 5, 6, 9, 31), False),
    ("*/15 * * * *", D(2024, 5, 6, 1, 45), True), ("*/15 * * * *", D(2024, 5, 6, 1, 50), False),
    ("0 9-17 * * *", D(2024, 5, 6, 17, 0), True), ("0 9-17 * * *", D(2024, 5, 6, 18, 0), False),
    ("0,30 * * * *", D(2024, 5, 6, 1, 30), True), ("1-10/3 * * * *", D(2024, 5, 6, 1, 7), True), ("1-10/3 * * * *", D(2024, 5, 6, 1, 8), False),
    ("5/20 * * * *", D(2024, 5, 6, 1, 25), True), ("5/20 * * * *", D(2024, 5, 6, 1, 26), False),
    ("0 0 * * mon", D(2024, 5, 6, 0, 0), True), ("0 0 * * mon", D(2024, 5, 7, 0, 0), False),
    ("0 0 * * 0", D(2024, 5, 5, 0, 0), True), ("0 0 * * 7", D(2024, 5, 5, 0, 0), True),          # 0 and 7 are both Sunday
    ("0 0 1 jan *", D(2024, 1, 1, 0, 0), True), ("0 0 1 jan *", D(2024, 2, 1, 0, 0), False),
    ("0 0 15 * mon", D(2024, 5, 15, 0, 0), True), ("0 0 15 * mon", D(2024, 5, 6, 0, 0), True),   # both restricted: day OR weekday
    ("0 0 15 * mon", D(2024, 5, 7, 0, 0), False), ("0 0 */2 * *", D(2024, 5, 3, 0, 0), True),
    ("0 0 ? * *", D(2024, 5, 3, 0, 0), True),
])
def test_cron_matching(expr, when, expected):
    assert CronExpression(expr).matches(when) is expected


@pytest.mark.parametrize("bad", ["", "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "a * * * *",
                                 "*/0 * * * *", "*/x * * * *", "5-1 * * * *", "1,,2 * * * *", "* * * foo *"])
def test_invalid_cron_expressions_are_rejected(bad):
    with pytest.raises(CronError):
        CronExpression(bad)


def test_next_run_skips_efficiently_across_days_months_and_years():
    nxt = lambda expr, after: CronExpression(expr).next_run(after)             # noqa: E731
    assert nxt("*/15 9-17 * * mon-fri", D(2024, 5, 3, 17, 50)) == D(2024, 5, 6, 9, 0)
    assert nxt("0 0 1 * *", D(2024, 5, 20, 12, 0)) == D(2024, 6, 1, 0, 0)
    assert nxt("0 0 29 2 *", D(2024, 3, 1, 0, 0)) == D(2028, 2, 29, 0, 0)               # the next leap day
    assert nxt("30 4 * * *", D(2024, 12, 31, 23, 59)) == D(2025, 1, 1, 4, 30)
    assert nxt("* * * * *", D(2024, 5, 6, 3, 4, 59)) == D(2024, 5, 6, 3, 5)
    assert nxt("0 0 31 2 *", D(2024, 1, 1)) is None                                      # February 31st never happens


# ---- fluent frequencies ----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("method,args,expected", [
    ("every_minute", (), "* * * * *"), ("every_two_minutes", (), "*/2 * * * *"), ("every_three_minutes", (), "*/3 * * * *"),
    ("every_four_minutes", (), "*/4 * * * *"), ("every_five_minutes", (), "*/5 * * * *"), ("every_ten_minutes", (), "*/10 * * * *"),
    ("every_fifteen_minutes", (), "*/15 * * * *"), ("every_thirty_minutes", (), "0,30 * * * *"), ("hourly", (), "0 * * * *"),
    ("hourly_at", (17,), "17 * * * *"), ("every_two_hours", (), "0 */2 * * *"), ("every_three_hours", (), "0 */3 * * *"),
    ("every_four_hours", (), "0 */4 * * *"), ("every_six_hours", (), "0 */6 * * *"), ("daily", (), "0 0 * * *"),
    ("daily_at", ("13:15",), "15 13 * * *"), ("at", ("2:05",), "5 2 * * *"), ("twice_daily", (1, 13), "0 1,13 * * *"),
    ("weekly", (), "0 0 * * 0"), ("weekly_on", (1, "8:00"), "0 8 * * 1"), ("monthly", (), "0 0 1 * *"), ("monthly_on", (4, "15:00"), "0 15 4 * *"),
    ("quarterly", (), "0 0 1 1-12/3 *"), ("yearly", (), "0 0 1 1 *"), ("yearly_on", (6, 15, "9:30"), "30 9 15 6 *"),
])
def test_frequency_helpers_build_the_right_cron_expression(app, method, args, expected):
    event = Schedule.call(lambda: None)
    getattr(event, method)(*args)
    assert event.expression == expected


def test_day_constraints_combine_with_a_time(app):
    event = Schedule.call(lambda: None).daily_at("9:00")
    expected = {"weekdays": "1-5", "weekends": "0,6", "sundays": "0", "mondays": "1", "tuesdays": "2", "wednesdays": "3", "thursdays": "4",
                "fridays": "5", "saturdays": "6"}
    for name, dow in expected.items():
        assert getattr(event, name)().expression == f"0 9 * * {dow}"
    assert event.days(1, 3).expression == "0 9 * * 1,3"
    for bad in ("25:00", "9:61", "x", "9:x"):
        with pytest.raises(ValueError):
            Schedule.call(lambda: None).daily_at(bad)
    with pytest.raises(CronError):
        Schedule.call(lambda: None).cron("nope")


# ---- running ----------------------------------------------------------------------------------------------------------------------------------
async def test_run_due_runs_only_what_is_due(app, client):
    Schedule.call(lambda: CALLS.append("every-minute")).every_minute().name("a")
    Schedule.call(lambda: CALLS.append("nine")).daily_at("9:00").name("b")

    async def async_task():
        CALLS.append("async")

    Schedule.call(async_task).hourly_at(5)
    ran = await app.make("schedule").run_due(D(2024, 5, 6, 9, 0))
    assert CALLS == ["every-minute", "nine"] and [e.description for e in ran] == ["a", "b"]
    CALLS.clear()
    await app.make("schedule").run_due(D(2024, 5, 6, 10, 5))
    assert CALLS == ["every-minute", "async"]
    assert (await app.make("schedule").due_events(D(2024, 5, 6, 3, 3)))[0].description == "a"


async def test_constraints_when_skip_between_environments_and_timezones(app, client):
    now = D(2024, 5, 6, 12, 0)
    assert await Schedule.call(lambda: 1).when(True).is_due(now) and not await Schedule.call(lambda: 1).when(False).is_due(now)
    assert not await Schedule.call(lambda: 1).skip(True).is_due(now) and await Schedule.call(lambda: 1).skip(lambda: False).is_due(now)

    async def yes():
        return True

    assert await Schedule.call(lambda: 1).when(yes).is_due(now) and not await Schedule.call(lambda: 1).skip(yes).is_due(now)
    assert await Schedule.call(lambda: 1).between("9:00", "17:00").is_due(now) and not await Schedule.call(lambda: 1).between("13:00", "17:00").is_due(now)
    assert not await Schedule.call(lambda: 1).unless_between("9:00", "17:00").is_due(now)
    assert await Schedule.call(lambda: 1).between("22:00", "6:00").is_due(D(2024, 5, 6, 23, 30)) and await Schedule.call(lambda: 1).between("22:00", "6:00").is_due(D(2024, 5, 6, 5, 0))
    assert not await Schedule.call(lambda: 1).between("22:00", "6:00").is_due(now)                    # windows that wrap midnight
    assert await Schedule.call(lambda: 1).environments("testing").is_due(now, "testing") and not await Schedule.call(lambda: 1).environments(["production"]).is_due(now, "testing")
    tokyo = Schedule.call(lambda: 1).daily_at("21:00").timezone("Asia/Tokyo")                          # 12:00 UTC == 21:00 JST
    assert await tokyo.is_due(D(2024, 5, 6, 12, 0, tzinfo=dt.timezone.utc)) and not await tokyo.is_due(D(2024, 5, 6, 13, 0, tzinfo=dt.timezone.utc))
    assert tokyo.next_due(D(2024, 5, 6, 12, 0, tzinfo=dt.timezone.utc)) == D(2024, 5, 7, 21, 0)
    assert await Schedule.call(lambda: 1).daily_at("12:00").is_due(D(2024, 5, 6, 12, 0, tzinfo=dt.timezone.utc))        # aware but no timezone set
    with pytest.raises(Exception):
        Schedule.call(lambda: 1).timezone("Mars/Base")


async def test_hooks_success_failure_and_logging(app, client):
    order = []

    def boom():
        raise RuntimeError("nope")

    ok = Schedule.call(lambda: order.append("run")).before(lambda: order.append("before")).after(lambda: order.append("after")).then(lambda: order.append("then")) \
        .on_success(lambda: order.append("success"))
    bad = Schedule.call(boom).on_failure(lambda exc: order.append(f"failure:{exc}"))
    quiet = Schedule.call(boom).name("quiet")
    await app.make("schedule").run_due(D(2024, 5, 6, 12, 0))
    assert order == ["before", "run", "success", "after", "then", "failure:nope"]
    assert ok.last_exception is None and isinstance(bad.last_exception, RuntimeError) and isinstance(quiet.last_exception, RuntimeError)


async def test_without_overlapping_and_one_server_locks(app, client):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow():
        CALLS.append("slow")
        started.set()
        await release.wait()

    event = Schedule.call(slow).name("slow").without_overlapping(5)
    now = D(2024, 5, 6, 12, 0)
    first = asyncio.ensure_future(event.run(app, now))
    await started.wait()
    assert await event.run(app, now) is False                                          # still running: skipped
    release.set()
    assert await first is True
    assert await event.run(app, now) is True and CALLS == ["slow", "slow"]            # the lock was released

    one = Schedule.call(lambda: CALLS.append("one")).name("one").on_one_server()
    assert await one.run(app, now) is True and await one.run(app, now) is False       # a second 'server' in the same minute loses
    assert await one.run(app, D(2024, 5, 6, 12, 1)) is True                           # the next minute is a new slot


async def test_background_events_run_concurrently(app, client):
    gate = asyncio.Event()

    async def waits():
        await gate.wait()
        CALLS.append("bg")

    Schedule.call(waits).every_minute().run_in_background().name("bg")
    Schedule.call(lambda: (CALLS.append("fg"), gate.set())).every_minute().name("fg")
    await app.make("schedule").run_due(D(2024, 5, 6, 12, 0))
    assert CALLS == ["fg", "bg"]                                                       # the foreground event ran while bg was waiting


class Ping(Job):
    async def handle(self):
        CALLS.append("ping-job")


async def test_command_job_and_exec_events(app, client):
    app.make("config").set("queue.default", "memory")
    kernel = app.make("console")

    class Hello(Command):
        signature = "say:hello {--times=1}"

        async def handle(self):
            CALLS.append(("hello", self.option("times")))
            return 0

    class Broken(Command):
        signature = "say:broken"

        async def handle(self):
            return 3

    kernel.register(Hello)
    kernel.register(Broken)
    Schedule.command("say:hello", {"times": "2"}).every_minute()
    broken = Schedule.command("say:broken").every_minute()
    Schedule.job(Ping(), "pings").every_minute()
    Schedule.exec("echo scheduled").every_minute()
    Process.fake({"echo*": "scheduled\n"})
    await app.make("schedule").run_due(D(2024, 5, 6, 12, 0))
    assert ("hello", "2") in CALLS and await app.make("queue").size("pings") == 1
    assert isinstance(broken.last_exception, RuntimeError) and "code 3" in str(broken.last_exception)
    app.make("process").assert_ran("echo scheduled")
    Process.fake({"false*": ProcessResult("false", 2, "", "bad thing")})
    failing = Schedule.exec("false now").every_minute()
    await app.make("schedule").run_due(D(2024, 5, 6, 12, 1))
    assert "exit code 2" in str(failing.last_exception) and "bad thing" in str(failing.last_exception)


async def test_schedule_commands(app, client):
    async def run(*argv):
        out = Output(io.StringIO(), colour=False)
        code = await app.make("console").run(list(argv), out)
        return code, out.stream.getvalue()

    code, text = await run("schedule:list")
    assert code == 0 and "No scheduled tasks" in text
    Schedule.call(lambda: CALLS.append("cmd")).every_minute().name("tick")
    Schedule.call(lambda: 1 / 0).every_minute().name("explodes")
    code, text = await run("schedule:list")
    assert "tick" in text and "* * * * *" in text
    code, text = await run("schedule:run")
    assert code == 1 and "Running [tick]" in text and "DONE" in text and "FAILED" in text and CALLS == ["cmd"]
    app.make("schedule").events.clear()
    assert (await run("schedule:run"))[1].strip() == "No scheduled commands are ready to run."
    Schedule.call(lambda: CALLS.append("worked")).every_minute().name("worker-task")
    code, text = await run("schedule:work", "--max-minutes=0")
    assert code == 0 and "worker started" in text and "worker-task" in text and "worked" in CALLS


# ---- Process ---------------------------------------------------------------------------------------------------------------------------------------
async def test_process_runs_real_commands_without_a_shell(app, client, tmp_path):
    proc = app.make("process")
    result = await proc.run(["python3", "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"])
    assert result.exit_code == 3 and result.output.strip() == "out" and result.error_output.strip() == "err" and result.failed() and not result.successful()
    with pytest.raises(ProcessFailed, match="exit code 3"):
        result.throw()
    ok = await proc.run("python3 -c \"print('a b')\"")
    assert ok.successful() and ok.throw() is ok and ok.see_in_output("a b")
    injected = await proc.run("echo hi; echo INJECTED")                                  # no shell: the semicolon is just an argument
    assert injected.output.strip() == "hi; echo INJECTED"
    shell = await proc.run("echo one && echo two", shell=True)
    assert shell.output.split() == ["one", "two"]
    assert (await proc.run("definitely-not-a-command-xyz")).exit_code == 127
    assert (await proc.path(str(tmp_path)).run(["python3", "-c", "import os; print(os.getcwd())"])).output.strip().endswith(tmp_path.name)
    assert (await proc.env({"KITSUNE_X": "42"}).run(["python3", "-c", "import os; print(os.environ['KITSUNE_X'])"])).output.strip() == "42"
    assert (await proc.input("piped\n").run(["python3", "-c", "import sys; print(sys.stdin.read().upper())"])).output.strip() == "PIPED"
    assert (await proc.run(["python3", "-c", "print(1)"], timeout=5, cwd=str(tmp_path))).successful()
    assert [r.output.strip() for r in await proc.pool([["python3", "-c", "print(1)"], ["python3", "-c", "print(2)"]])] == ["1", "2"]


async def test_process_timeouts_and_background_handles(app, client):
    proc = app.make("process")
    with pytest.raises(ProcessTimedOut, match="timeout of 0.2"):
        await proc.timeout(0.2).run(["python3", "-c", "import time; time.sleep(5)"])
    running = await proc.start(["python3", "-c", "import time; time.sleep(5)"])
    assert running.running() and running.pid > 0
    running.kill()
    await running._proc.wait()
    assert not running.running()
    running.kill()                                                                         # killing twice is harmless
    quick = await proc.start("python3 -c \"print('done')\"")
    assert (await quick.wait()).output.strip() == "done"


async def test_process_fake_and_assertions(app, client):
    proc = Process.fake({"git *": "main\n", "make *": ProcessResult("make", 2, "", "no rule")})
    assert (await proc.run("git branch")).output == "main\n" and (await proc.run(["make", "all"])).exit_code == 2
    assert (await proc.run("something else")).exit_code == 0
    proc.assert_ran("git *")
    proc.assert_not_ran("rm *")
    with pytest.raises(AssertionError):
        proc.assert_ran("rm *")
    with pytest.raises(AssertionError):
        proc.assert_not_ran("git *")
    assert proc._fake_result("x") is not None


@pytest.mark.parametrize("expr,field,present", [("7 * * * *", "minutes", 7), ("0 7 * * *", "hours", 7), ("0 0 7 * *", "days", 7), ("0 0 1 7 *", "months", 7)])
def test_the_number_seven_is_only_special_in_the_weekday_field(expr, field, present):
    assert present in getattr(CronExpression(expr), field)                                # regression: 7 used to be rewritten to 0 everywhere


def test_a_daily_job_still_runs_on_the_7th_of_the_month():
    assert CronExpression("0 21 * * *").next_run(D(2024, 5, 6, 21, 0)) == D(2024, 5, 7, 21, 0)
