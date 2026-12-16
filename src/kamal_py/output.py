"""Terminal feedback for the CLI. Command results and child processes own stdout."""

import os
import re
import sys
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from functools import cached_property
from time import monotonic

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn, TimeElapsedColumn
from rich.text import Text


def _console() -> Console:
    plain = not sys.stderr.isatty() or "NO_COLOR" in os.environ or "CI" in os.environ
    return Console(
        stderr=True,
        markup=False,
        highlight=False,
        force_terminal=False if plain else None,
        force_interactive=False if plain else None,
    )


def _literal(value: str) -> str:
    # Strip terminal controls from subprocess errors and user-supplied strings.
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", value)


def _elapsed(start: float) -> str:
    seconds = monotonic() - start
    return f"{seconds:.1f}s" if seconds >= 1 else f"{seconds * 1000:.0f}ms"


def trace(host: str, command: str) -> None:
    """Print a redacted command without inserting line breaks in copyable arguments."""
    _console().print(
        Text.assemble((f"[{_literal(host)}] ", "cyan"), _literal(command)), soft_wrap=True
    )


def error(message: str, label: str = "Error") -> None:
    """Print a diagnostic literally, including any exception notes."""
    _console().print(Text.assemble((f"{label}: ", "bold red"), _literal(message)), soft_wrap=True)


def warning(message: str) -> None:
    """Keep build warnings visible even when progress is disabled."""
    _console().print(Text.assemble(("Warning: ", "bold yellow"), _literal(message)), soft_wrap=True)


class Reporter:
    """Render one session's concurrent steps on stderr, with a line-oriented fallback."""

    def __init__(self, *, enabled: bool, dry: bool, verbose: bool) -> None:
        self.enabled = enabled
        self.dry = dry
        self.verbose = verbose
        self.console = _console()
        self._streams = 0

    @contextmanager
    def deployment(
        self, action: str, service: str, destination: str, version: str, hosts: int
    ) -> Generator[None]:
        """Identify the target before changes and finish only after cleanup and hooks."""
        if not self.enabled:
            yield
            return
        start = monotonic()
        title = f"{action.capitalize()} {service}"
        count = f"{hosts} host" if hosts == 1 else f"{hosts} hosts"
        details = " · ".join(filter(None, [destination, version, count]))
        self.console.print(
            Text.assemble(
                ("Preview  " if self.dry else "", "bold yellow"),
                (title, "bold cyan"),
                (f"  {details}", "dim"),
            ),
            soft_wrap=True,
        )
        try:
            yield
        except BaseException:
            self.console.print(f"✗ {title} failed after {_elapsed(start)}", style="bold red")
            raise
        else:
            if not self.dry:
                self.console.print(
                    Text.assemble(
                        ("✓ ", "bold green"),
                        (f"{title} complete", "bold"),
                        (f" in {_elapsed(start)}", "dim"),
                    )
                )

    @contextmanager
    def step(self, label: str, detail: str = "", *, stream: bool = False) -> Generator[None]:
        """Time a step without redrawing over build output, shell commands or hooks."""
        if not self.enabled:
            yield
            return
        aligned = self.console.is_interactive and self.console.width >= 72 and not self.dry
        name = _literal(label)
        line = Text.assemble(
            (name.ljust(25) if aligned else name, "bold"),
            (f"  {_literal(detail)}" if detail else "", "cyan"),
        )
        if self.dry:
            self.console.print(Text.assemble(("  → ", "cyan"), line), soft_wrap=True)
            yield
            return
        start = monotonic()
        task = None
        if stream or self.verbose or "CI" in os.environ:
            self.console.print(Text.assemble(("  → ", "cyan"), line), soft_wrap=True)
        elif self.console.is_interactive:
            task = self._live.add_task(line.plain, total=None)
            if not self._streams and len(self._live.task_ids) == 1:
                self._live.start()
        mark = ("  ✗ ", "bold red")
        try:
            with self.pause() if stream else nullcontext():
                yield
            mark = ("  ✓ ", "green")
        finally:
            if task is not None:
                self._live.remove_task(task)
                if not self._live.task_ids:
                    self._live.stop()
                elif not self._streams:
                    self._live.refresh()
            if aligned:
                line.pad_right(max(0, 49 - line.cell_len))
            self.console.print(
                Text.assemble(mark, line, (f"  {_elapsed(start)}", "dim")), soft_wrap=True
            )

    @contextmanager
    def pause(self) -> Generator[None]:
        """Let child processes write directly until the last concurrent stream closes."""
        if not self.enabled or self.dry or self.verbose or not self.console.is_interactive:
            yield
            return
        if not self._streams and self._live.task_ids:
            self._live.stop()
        self._streams += 1
        try:
            yield
        finally:
            self._streams -= 1
            if not self._streams and self._live.task_ids:
                self._live.start()

    @cached_property
    def _live(self) -> Progress:
        return Progress(
            SpinnerColumn(style="cyan"),
            TextColumn("{task.description}", markup=False),
            TimeElapsedColumn(),
            console=self.console,
            transient=True,
            redirect_stdout=False,
            redirect_stderr=False,
        )
