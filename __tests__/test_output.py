import asyncio
import sys
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from time import sleep

import pytest

from kamal_py.config import SSH
from kamal_py.output import Reporter, error, trace
from kamal_py.runtime import Failure, Node


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> StringIO:
    output = StringIO()
    monkeypatch.setattr(output, "isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm-256color")
    for name in ("CI", "NO_COLOR", "TTY_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)
    return output


def test_overlapping_steps_restore_terminal_after_failure(terminal: StringIO) -> None:
    with redirect_stderr(terminal):
        reporter = Reporter(enabled=True, dry=False, verbose=False)
        with pytest.raises(RuntimeError), reporter.step("Boot web", "web.test"):
            with reporter.step("Boot worker", "worker.test"):
                pass
            raise RuntimeError
    log = terminal.getvalue()
    assert "worker.test" in log and "web.test" in log
    assert "✓" in log and "✗" in log
    assert log.count("\x1b[?25l") == log.count("\x1b[?25h") == 1


@pytest.mark.parametrize("setting", ["NO_COLOR", "CI"])
def test_plain_logs_are_literal(
    terminal: StringIO, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setenv(setting, "1")
    with redirect_stderr(terminal):
        with Reporter(enabled=True, dry=False, verbose=False).step("Run", "host"):
            if setting == "CI":
                assert "→ Run  host" in terminal.getvalue()
            trace("host", "echo '[red]literal[/red]'")
        error("bad [option]\x1b[2J")
    log = terminal.getvalue()
    assert "\x1b" not in log and "\r" not in log
    assert "[host] echo '[red]literal[/red]'" in log and "Error: bad [option]" in log


def test_hook_pauses_parent_spinner(terminal: StringIO) -> None:
    with redirect_stderr(terminal):
        reporter = Reporter(enabled=True, dry=False, verbose=False)
        with reporter.step("Acquire lock", "app.test"):
            with reporter.step("Run hook", "pre-connect", stream=True):
                terminal.write("hook started\n")
                sleep(0.15)
                terminal.write("hook finished\n")
    log = terminal.getvalue()
    assert "hook started\nhook finished\n" in log
    assert log.count("\x1b[?25l") == log.count("\x1b[?25h") == 2


@pytest.mark.parametrize("code", [0, 2])
def test_docker_stream_lifecycle(terminal: StringIO, code: int) -> None:
    async def run() -> None:
        reporter = Reporter(enabled=True, dry=False, verbose=False)
        script = """
import sys, time
assert sys.stdin.buffer.read() == b'private' * 20000
print('building layer', flush=True)
time.sleep(.2)
print('final diagnostic', file=sys.stderr, end='')
sys.exit(int(sys.argv[1]))
"""
        with reporter.step("Build image"):
            await Node("", SSH(), False).run(
                sys.executable, "-c", script, str(code), stdin=b"private" * 20000, stream=reporter
            )

    with redirect_stderr(terminal):
        if code:
            with pytest.raises(Failure):
                asyncio.run(run())
        else:
            asyncio.run(run())
    log = terminal.getvalue()
    assert "│ building layer" in log and "private" not in log
    assert "\x1b[2K" in log and log.count("\x1b[?25h") == 1
    if code:
        assert "building layer\nfinal diagnostic" in log and "✗" in log
    else:
        assert "✓" in log and "building layer" not in log.rsplit("\x1b[?25h", 1)[1]


def test_paused_docker_output_streams_directly(
    terminal: StringIO, capfd: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    ready = tmp_path / "ready"
    script = """
import pathlib, sys, time
print('docker layer', flush=True)
pathlib.Path(sys.argv[1]).touch()
time.sleep(10)
"""

    async def run() -> None:
        reporter = Reporter(enabled=True, dry=False, verbose=False)
        with reporter.step("Outer", stream=True), reporter.step("Pull"):
            task = asyncio.create_task(
                Node("", SSH(), False).run(
                    sys.executable, "-c", script, str(ready), stream=reporter
                )
            )
            try:
                async with asyncio.timeout(3):
                    while not ready.exists():
                        await asyncio.sleep(0.01)
                assert not task.done()
                assert "docker layer" in capfd.readouterr().out
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    with redirect_stderr(terminal):
        asyncio.run(run())


def test_cancel_drains_shutdown_diagnostics(terminal: StringIO, tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    script = """
import pathlib, signal, sys, time
def stop(*_):
    print("shutdown output" * 50000)
    print("shutdown complete", flush=True)
    sys.exit(1)
signal.signal(signal.SIGTERM, stop)
pathlib.Path(sys.argv[1]).touch()
time.sleep(10)
"""

    async def run() -> None:
        reporter = Reporter(enabled=True, dry=False, verbose=False)
        with reporter.step("Pull"):
            task = asyncio.create_task(
                Node("", SSH(), False).run(
                    sys.executable, "-c", script, str(ready), stream=reporter
                )
            )
            async with asyncio.timeout(4):
                while not ready.exists():
                    await asyncio.sleep(0.01)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    with redirect_stderr(terminal):
        asyncio.run(run())
    assert "shutdown complete" in terminal.getvalue()
