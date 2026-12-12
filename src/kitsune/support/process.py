"""``Process``: run external commands. No shell is involved unless you ask for one (``shell=True``)."""

from __future__ import annotations

import asyncio
import fnmatch
import os
import shlex
from dataclasses import dataclass
from typing import Any


class ProcessFailed(RuntimeError):
    def __init__(self, result: "ProcessResult") -> None:
        super().__init__(f"The command [{result.command}] failed with exit code {result.exit_code}.\n{result.error_output.strip()}")
        self.result = result


class ProcessTimedOut(RuntimeError):
    pass


@dataclass
class ProcessResult:
    command: str
    exit_code: int
    output: str = ""
    error_output: str = ""

    def successful(self) -> bool:
        return self.exit_code == 0

    def failed(self) -> bool:
        return self.exit_code != 0

    def throw(self) -> "ProcessResult":
        if self.failed():
            raise ProcessFailed(self)
        return self

    def see_in_output(self, text: str) -> bool:
        return text in self.output


class RunningProcess:
    def __init__(self, proc: asyncio.subprocess.Process, command: str, timeout: float | None) -> None:
        self._proc, self.command, self._timeout = proc, command, timeout

    @property
    def pid(self) -> int:
        return self._proc.pid

    def running(self) -> bool:
        return self._proc.returncode is None

    def kill(self) -> None:
        if self.running():
            self._proc.kill()

    async def wait(self, input: bytes | None = None) -> ProcessResult:
        try:
            out, err = await asyncio.wait_for(self._proc.communicate(input), self._timeout)
        except asyncio.TimeoutError:
            self.kill()
            await self._proc.wait()
            raise ProcessTimedOut(f"The command [{self.command}] exceeded the timeout of {self._timeout} seconds.")
        return ProcessResult(self.command, self._proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace"))


class PendingProcess:
    def __init__(self, manager: "ProcessManager") -> None:
        self.manager = manager
        self._cwd: str | None = None
        self._env: dict[str, str] = {}
        self._timeout: float | None = 60
        self._input: bytes | None = None

    def path(self, cwd: str) -> "PendingProcess":
        self._cwd = cwd
        return self

    def env(self, env: dict[str, str]) -> "PendingProcess":
        self._env.update(env)
        return self

    def timeout(self, seconds: float | None) -> "PendingProcess":
        self._timeout = seconds
        return self

    def input(self, data: bytes | str) -> "PendingProcess":
        self._input = data.encode() if isinstance(data, str) else data
        return self

    async def start(self, command: str | list[str], shell: bool = False) -> RunningProcess:
        text = command if isinstance(command, str) else shlex.join(command)
        env = {**os.environ, **self._env}
        if shell:
            proc = await asyncio.create_subprocess_shell(text, cwd=self._cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                         stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        else:
            argv = shlex.split(command) if isinstance(command, str) else list(command)
            proc = await asyncio.create_subprocess_exec(*argv, cwd=self._cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        return RunningProcess(proc, text, self._timeout)

    async def run(self, command: str | list[str], shell: bool = False) -> ProcessResult:
        fake = self.manager._fake_result(command if isinstance(command, str) else shlex.join(command))
        if fake is not None:
            return fake
        try:
            return await (await self.start(command, shell)).wait(self._input)
        except FileNotFoundError as exc:
            return ProcessResult(command if isinstance(command, str) else shlex.join(command), 127, "", str(exc))


class ProcessManager:
    def __init__(self, app: Any = None) -> None:
        self.app = app
        self._fakes: dict[str, ProcessResult] | None = None
        self.ran: list[str] = []

    def _fake_result(self, command: str) -> ProcessResult | None:
        if self._fakes is None:
            return None
        self.ran.append(command)
        for pattern, result in self._fakes.items():
            if fnmatch.fnmatchcase(command, pattern):
                return ProcessResult(command, result.exit_code, result.output, result.error_output)
        return ProcessResult(command, 0)

    def pending(self) -> PendingProcess:
        return PendingProcess(self)

    def path(self, cwd: str) -> PendingProcess:
        return self.pending().path(cwd)

    def env(self, env: dict[str, str]) -> PendingProcess:
        return self.pending().env(env)

    def timeout(self, seconds: float | None) -> PendingProcess:
        return self.pending().timeout(seconds)

    def input(self, data: bytes | str) -> PendingProcess:
        return self.pending().input(data)

    async def run(self, command: str | list[str], shell: bool = False, **options: Any) -> ProcessResult:
        pending = self.pending()
        if "timeout" in options:
            pending.timeout(options["timeout"])
        if "cwd" in options:
            pending.path(options["cwd"])
        return await pending.run(command, shell)

    async def start(self, command: str | list[str], shell: bool = False) -> RunningProcess:
        return await self.pending().start(command, shell)

    async def pool(self, commands: list[str | list[str]]) -> list[ProcessResult]:
        """Run several commands concurrently; results keep the order of ``commands``."""
        return list(await asyncio.gather(*[self.run(c) for c in commands]))

    def fake(self, results: dict[str, ProcessResult | str] | None = None) -> "ProcessManager":
        self._fakes = {k: (v if isinstance(v, ProcessResult) else ProcessResult(k, 0, v)) for k, v in (results or {}).items()}
        self.ran = []
        return self

    def assert_ran(self, pattern: str) -> None:
        assert any(fnmatch.fnmatchcase(c, pattern) for c in self.ran), f"No process matching [{pattern}] was run. Ran: {self.ran}"

    def assert_not_ran(self, pattern: str) -> None:
        assert not any(fnmatch.fnmatchcase(c, pattern) for c in self.ran), f"A process matching [{pattern}] was run."
